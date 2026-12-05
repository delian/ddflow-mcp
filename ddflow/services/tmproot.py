"""The project-local temp root (TMP-root, D-project-local-tmp-2026-11-23).

Everything ddflow makes in a temporary place lives under ONE folder of the project, ``<project>/
.ddflow/local/tmp`` (``[tmp].root``), one ``<lane>/`` subfolder per lane, mode 0700, git-ignored:
ci scratch trees and their venvs, gate scratch space, lane launch homes, pytest's base temp. The
system temp directory is used only when the operator opts in (``[tmp].allow_system``, or an explicit
``[tmp].root`` outside the project): ddflow never picks `/tmp` itself.

* `shared_root` / `lane_dir` resolve the folders (pure; ``create=True`` makes them).
* `active` is the scope a command runs in: `tempfile`, `fsio` and the environment every child
  inherits (``TMPDIR``, pytest's ``PYTEST_DEBUG_TEMPROOT``) point at the lane folder, which is
  private and present from the moment it is exported.
* `env_for` is the environment of a child started for ANOTHER lane (a lane launch): that lane's own
  private folder, never the launcher's.
* `socket_dir` is a short per-lane folder for Unix sockets (a path is at most 107 bytes); it fails
  closed, naming the length, rather than hand back a path `bind` would refuse. (The pty adapter,
  `adapters.pty`, can also reach a longer path through a directory descriptor on Linux; a socket user
  without that, and a portable one, takes this folder.)
* `ensure_room` / `report` bound a lane's folder by ``[tmp].max_bytes``.
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import re
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.digest import content_digest
from ..config import Config
from ..infra import fsio as IFS
from ..infra import worktree as _W

#: The AF_UNIX `sun_path` limit on Linux, bytes (108 with the NUL).
SOCKET_PATH_MAX = 107
#: Bytes a socket file name may need below the socket dir (``ddflow-<12 hex>.sock`` and slack).
SOCKET_NAME_ROOM = 20
#: Longest lane folder name; a longer lane name is cut and given a short hash.
LANE_NAME_MAX = 48
#: Most files `usage` counts before it says "at least".
SCAN_MAX_FILES = 200_000
#: Largest subfolders a refusal names.
TOP_NAMED = 3
_LANE_OK = re.compile(r"[^A-Za-z0-9._-]+")
#: TempPathFactory's run, xdist-worker and per-test directory grammar.
_RUN_DIR = re.compile(r"pytest-\d+")
_WORKER_DIR = re.compile(r"popen-gw\d+")


#: (lane folder, cap) of the open `active` scopes, innermost last: what `ensure_room_active` checks.
_OPEN: list[tuple[Path, int, Path, Config]] = []


class TmpError(Exception):
    """A temp root that cannot be used (too deep for a socket, over its size cap)."""


def lane_name(lane: str) -> str:
    """A folder name for ``lane``: plain characters, never a path, at most `LANE_NAME_MAX`."""
    name = _LANE_OK.sub("-", (lane or "").strip()).strip(".-")
    if not name:
        return "lane"
    if len(name) > LANE_NAME_MAX:
        digest = content_digest(lane, length=8)
        name = f"{name[: LANE_NAME_MAX - 9]}-{digest}"
    return name


def _project(repo: Path) -> Path:
    return Path(repo)


def shared_root(repo: Path, cfg: Config) -> Path:
    """The folder all lanes' temporary folders are in. ``[tmp].root`` when set (relative to the
    project), else the project's ``.ddflow/local/tmp``, else (``allow_system``) the system temp."""
    root = (cfg.tmp.root or "").strip()
    if root:
        p = Path(root).expanduser()
        return p if p.is_absolute() else _project(repo) / p
    if cfg.tmp.allow_system:
        return fsio.system_temp_root()
    return _project(repo) / ".ddflow" / "local" / "tmp"


def is_system(repo: Path, cfg: Config) -> bool:
    """True when the root is the system temp (the explicit opt-in)."""
    return not (cfg.tmp.root or "").strip() and bool(cfg.tmp.allow_system)


def lane_dir(repo: Path, cfg: Config, lane: str, *, create: bool = False) -> Path:
    """``<root>/<lane>``; created private (0700) when asked."""
    d = shared_root(repo, cfg) / lane_name(lane)
    if create:
        make_private(d)
    return d


def make_private(d: Path) -> None:
    """``d`` and its parents up to the shared root: directories with mode 0700, the topmost with a
    ``.gitignore`` of ``*`` of its own (so an explicit root inside the project is never committed)."""
    parent = d.parent
    fresh = not parent.exists()
    fsio.ensure_ignored_dir(parent, comment="ddflow temporary data: never committed")
    if (
        fresh
    ):  # a folder that was already there (an explicit root like /srv/tmp) is not ours to chmod
        with contextlib.suppress(OSError):
            parent.chmod(0o700)
    d.mkdir(mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        d.chmod(0o700)


def env_for(repo: Path, cfg: Config, lane: str, *, create: bool = True) -> dict[str, str]:
    """The environment a child started for ``lane`` gets: its OWN lane folder as ``TMPDIR``,
    ``TMP``, ``TEMP`` and ``PYTEST_DEBUG_TEMPROOT`` (not the launcher's), plus package caches
    inside the project. These variables route harness/runtime/tool-output temp spills to the
    lane root. The folder is made private before export; ``create=False`` is for a caller that
    already made it. Empty for the system opt-in."""
    if is_system(repo, cfg):
        return {}
    lane_path = lane_dir(repo, cfg, lane, create=create)
    env = {
        "TMPDIR": str(lane_path),
        "TMP": str(lane_path),
        "TEMP": str(lane_path),
        "PYTEST_DEBUG_TEMPROOT": str(lane_path),
    }
    for name in cfg.tmp.spill_env:  # a harness's OWN spill variable (descriptor-less contract)
        if isinstance(name, str) and name and "=" not in name and "\x00" not in name:
            env[name] = str(lane_path)
    if cfg.tmp.cache_in_project:
        cache = shared_root(repo, cfg) / "cache"
        env["UV_CACHE_DIR"] = str(cache / "uv")
        env["XDG_CACHE_HOME"] = str(cache / "xdg")
    return env


def lane_env(repo: Path, cfg: Config, lane: str) -> dict[str, str]:
    """`env_for` for a lane about to LAUNCH: refused (`TmpError`) when its folder is over the cap,
    otherwise made, so the child finds it."""
    trim_cache(repo, cfg)
    trim_spill(repo, cfg, lane)
    ensure_room(repo, cfg, lane)
    return env_for(repo, cfg, lane, create=True)


def spill_gap(repo: Path, cfg: Config, harness: str) -> str:
    """Why this harness's tool-output spill is NOT confined to the lane folder ("" when the
    contract holds): the system opt-in, or a harness `[tmp].spill_unrelocatable` lists."""
    if is_system(repo, cfg):
        return "the system temp is in use ([tmp].allow_system or an outside [tmp].root): tool-output spill is not isolated"
    if harness in cfg.tmp.spill_unrelocatable:
        return f"harness {harness!r} cannot relocate its tool-output spill: it may write outside the lane temp folder"
    return ""


def _spill_entries(lane: Path, cfg: Config) -> list[tuple[float, int, Path]]:
    """Direct children of the lane folder whose NAME matches a `[tmp].spill_globs` pattern
    (fnmatch on the name: ``..``, ``.`` or a pattern with a separator can never reach beyond it)."""
    pats = [p for p in cfg.tmp.spill_globs if isinstance(p, str) and p]
    try:
        names = sorted(p.name for p in lane.iterdir())
    except OSError:
        return []
    found = [lane / n for n in names if any(fnmatch.fnmatchcase(n, p) for p in pats)]
    out = []
    for p in found:
        try:
            st = p.lstat()
            size = st.st_size if not p.is_dir() or p.is_symlink() else usage(p, tolerant=True).bytes
        except OSError:
            continue
        out.append((st.st_mtime, size, p))
    return sorted(out)


def trim_spill(repo: Path, cfg: Config, lane: str) -> int:
    """Remove the OLDEST spill files of the lane folder until the rest fit `[tmp].spill_max_bytes`;
    returns the bytes removed. Only direct children matching `[tmp].spill_globs` are touched, and a
    symlink is unlinked, never followed."""
    if is_system(repo, cfg):
        return 0
    d = lane_dir(repo, cfg, lane)
    if not d.is_dir():
        return 0
    entries = _spill_entries(d, cfg)
    total = sum(size for _, size, _ in entries)
    removed = 0
    for _, size, p in entries:
        cap = int(cfg.tmp.spill_max_bytes)
        if cap and total <= cap:  # cap 0 removes every spill entry, empty ones too
            break
        try:
            if p.is_dir() and not p.is_symlink():
                IFS.rmtree_owned(p)
            else:
                p.unlink()
        except OSError:
            continue
        total -= size
        removed += size
    return removed


@contextlib.contextmanager
def active(repo: Path, cfg: Config, lane: str) -> Iterator[Path]:
    """Run a block with the lane's temp folder as the process's temp directory (``tempfile``,
    `fsio`, and the environment of every child). The folder is made before it is exported.
    The system opt-in changes nothing."""
    path = lane_dir(repo, cfg, lane)
    if is_system(repo, cfg):
        yield path
        return
    shared = shared_root(repo, cfg)
    try:  # made now, not at first use: the folder is exported to every child (PYTEST_DEBUG_TEMPROOT
        make_private(path)  # is a root pytest makes `pytest-of-<user>` in WITHOUT parents)
    except OSError as e:
        raise TmpError(
            f"cannot make the temp folder {path}: {e.strerror or e}; set [tmp].root to a "
            "folder that can be made (`ddflow config tmp.root <folder>`) or [tmp].allow_system"
        ) from e
    _OPEN.append((path, int(cfg.tmp.max_bytes), Path(repo), cfg))
    try:
        with fsio.temp_scope(
            shared, path, env_for(repo, cfg, lane, create=False), make=lambda: make_private(path)
        ):
            yield path
    finally:
        _OPEN.pop()


def socket_dir(repo: Path, cfg: Config, lane: str, *, create: bool = False) -> Path:
    """A SHORT per-lane folder for Unix sockets: ``<root>/s/<hash of the lane>``. The path plus a
    socket name must fit the AF_UNIX limit (`SOCKET_PATH_MAX` bytes); a deep project path does not,
    and then this raises with the length instead of returning a path `bind` would refuse."""
    short = content_digest(lane, length=8)
    d = shared_root(repo, cfg) / "s" / short
    need = len(str(d).encode()) + 1 + SOCKET_NAME_ROOM
    if need > SOCKET_PATH_MAX:
        raise TmpError(
            f"the socket folder {d} would need {need} bytes for a socket path, past the "
            f"{SOCKET_PATH_MAX} a Unix socket allows: set a shorter [tmp].root "
            "(`ddflow config tmp.root /short/path`)"
        )
    if create:
        make_private(d.parent)
        d.mkdir(mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            d.chmod(0o700)
    return d


@dataclass(frozen=True)
class Usage:
    bytes: int = 0
    files: int = 0
    truncated: bool = False
    top: tuple[tuple[str, int], ...] = ()  #: (subfolder, bytes), largest first
    error: str = ""  #: why this is not a trustworthy measurement (bounded, local metadata)
    #: Entries a tolerant measurement skipped because they vanished or a listing changed under it.
    skipped: int = 0


def _pytest_invocation(path: Path) -> bool:
    """Is ``path`` TempPathFactory's per-test root, not merely a same-named directory?

    Only the immediate ``test_*`` child of a run (or of its ``popen-gwN`` worker) below
    ``pytest-of-<user>/pytest-N`` qualifies. Nested repositories retain the identity of the test
    that owns them; a copied or aliased path cannot create a new accounting unit by name alone.
    """
    if not path.name.startswith("test_"):
        return False
    parent = path.parent
    if _RUN_DIR.fullmatch(parent.name):
        return parent.parent.name.startswith("pytest-of-") and len(parent.parent.name) > len(
            "pytest-of-"
        )
    return (
        _WORKER_DIR.fullmatch(parent.name) is not None
        and _RUN_DIR.fullmatch(parent.parent.name) is not None
        and parent.parent.parent.name.startswith("pytest-of-")
        and len(parent.parent.parent.name) > len("pytest-of-")
    )


def _pytest_current_alias(path: Path) -> bool:
    """Is this TempPathFactory's safe ``_current`` link to its own numbered real test root?

    The link may be absolute (pytest's normal form) or relative, but its target must be a direct
    sibling numbered test directory with the same (possibly length-truncated) basename prefix.
    The target is inspected without following the link, and its real contents are still measured
    under that numbered path. Any escape, non-directory or additional alias is invalid; a dangling
    direct sibling is stale cleanup state after its numbered target has been removed.
    """
    if not path.name.endswith("current") or not _pytest_invocation(path):
        return False
    target = path.readlink()
    sibling = target if target.is_absolute() else path.parent / target
    if sibling.parent != path.parent:
        return False
    link_stem = path.name[: -len("current")]
    numbered_stem = target.name.rstrip("0123456789")
    if (
        not target.name.startswith("test_")
        or numbered_stem == target.name
        or not (target.name.startswith(link_stem) or link_stem.startswith(numbered_stem))
    ):
        return False
    try:
        info = (path.parent / target.name).stat(follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _real_root_stat(path: Path) -> Any | None:
    """Stat an admitted root, with absence distinct from an alias or malformed object."""
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise _AliasedInvocation("temp root aliases another directory")
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(20, "temp root is not a directory")
    return info


def _directory_version(value: Any) -> tuple[int, int, int, int, int]:
    return value.st_dev, value.st_ino, value.st_nlink, value.st_mtime_ns, value.st_ctime_ns


class _AliasedInvocation(OSError):
    """A scoped test root that is a symlink instead of its admitted real directory."""


def _read_error(exc: OSError) -> str:
    """A safe failure label: no home path, filename, credentials or tree contents."""
    if isinstance(exc, _AliasedInvocation):
        return "could not read an aliased pytest invocation root"
    detail = f": {exc.strerror}" if exc.strerror else ""
    return f"could not read a stable temp tree ({type(exc).__name__}{detail})"


def _directory_entries(path: Path, race: _Race) -> Iterator[Path]:
    """Stream one directory without materialising its contents or following links.

    ``max_files`` can therefore stop even a huge single directory without first allocating a
    list of every entry. A completed listing verifies that the directory did not change while
    it was read; an early file-cap stop is already unavailable and needs no further validation.
    A tolerant ``race`` (a regenerable cache other writers share) counts a directory that
    vanishes or changes under the listing as a skip instead of an error.
    """
    if race.tolerant:
        try:
            yield from _tolerant_entries(path, race)
        except FileNotFoundError:
            race.vanished += 1
        return
    before = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise NotADirectoryError(20, "not a real directory")
    yield from path.iterdir()
    after = path.stat(follow_symlinks=False)
    if _directory_version(before) != _directory_version(after):
        raise OSError(116, "directory changed while it was listed")


def _tolerant_entries(path: Path, race: _Race) -> Iterator[Path]:
    before = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise NotADirectoryError(20, "not a real directory")
    yield from path.iterdir()
    if _directory_version(before) != _directory_version(path.stat(follow_symlinks=False)):
        race.changed += 1


@dataclass
class _Race:
    """What a tolerant measurement skipped: entries that vanished, listings that changed."""

    tolerant: bool = False
    vanished: int = 0
    changed: int = 0

    @property
    def skipped(self) -> int:
        return self.vanished + self.changed


def _entry_stat(entry: Path, race: _Race) -> Any | None:
    """``entry``'s lstat; None for one that vanished under a tolerant measurement (counted)."""
    try:
        return entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        if not race.tolerant:
            raise
        race.vanished += 1
        return None


@dataclass
class _Budget:
    """File count shared only by the active traversal slices of one invocation."""

    files: int = 0


def _require_same_root(original: Any, base: Path, race: _Race, truncated: bool) -> None:
    """A strict, finished measurement fails when its root changed while it ran."""
    if race.tolerant or truncated:
        return
    if _directory_version(original) != _directory_version(base.stat(follow_symlinks=False)):
        raise OSError(116, "temp root changed during measurement")


def usage(path: Path, *, max_files: int = SCAN_MAX_FILES, tolerant: bool = False) -> Usage:
    """Measure every regular-file byte below ``path`` and its largest immediate children.

    ``max_files`` bounds each unscoped tree and each TempPathFactory invocation root separately,
    never the aggregate of thousands of independent retained tests. Nested fixture repositories
    belong to their invocation. Every subtree is read once per explicit call; no process-global
    cache can hide later modifications. Symlinks are not followed. Read/list/stat failures,
    malformed roots, unexpected aliases and races detected during a listing are errors, never
    empty or passing measurements; this is not an atomic snapshot of an actively changing tree.
    Once any invocation exceeds the file guard the lane is already unavailable: scanning stops,
    and its partial counters describe the refusal rather than fabricating a complete measurement.

    ``tolerant`` is for a regenerable tree other processes write at the same time (the shared
    package cache): an entry that vanishes, or a listing that changes while it is read, is skipped
    and counted in ``Usage.skipped`` (one pass, so the work stays bounded), never an error. A tree
    that cannot be read at all (permission, not a directory, the file cap) is still an error.
    """
    base = Path(path)
    race = _Race(tolerant)
    total = files = 0
    per: dict[str, int] = {}
    unscoped = _Budget()

    def result(*, truncated: bool = False, error: str = "") -> Usage:
        top = tuple(sorted(per.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_NAMED])
        return Usage(total, files, truncated, top, error, race.skipped)

    try:
        original = _real_root_stat(base)
    except OSError as exc:
        return result(error=_read_error(exc))
    if original is None:
        return result()

    truncated = False
    # Active-depth iterators only: no list of a wide directory's entries or sibling trees.
    frames: list[tuple[Iterator[Path], str, _Budget | None]] = [
        (_directory_entries(base, race), "", None)
    ]
    try:
        while frames:
            entries, group, invocation = frames[-1]
            try:
                entry = next(entries)
            except StopIteration:
                frames.pop()
                continue
            child = entry
            child_group = entry.name if not group else group
            info = _entry_stat(entry, race)
            if info is None:
                continue
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                if (
                    invocation is None
                    and _pytest_invocation(child)
                    and not _pytest_current_alias(child)
                ):
                    raise _AliasedInvocation("aliased pytest invocation root")
                continue
            if stat.S_ISDIR(mode):
                child_invocation = invocation
                if invocation is None and _pytest_invocation(child):
                    child_invocation = _Budget()
                frames.append((_directory_entries(child, race), child_group, child_invocation))
                continue
            if not stat.S_ISREG(mode):
                continue
            budget = unscoped if invocation is None else invocation
            if budget.files >= max_files:
                truncated = True
                break
            budget.files += 1
            size = info.st_size
            files += 1
            total += size
            per[child_group] = per.get(child_group, 0) + size
        _require_same_root(original, base, race, truncated)
    except OSError as exc:
        return result(error=_read_error(exc))
    return result(truncated=truncated)


def ensure_room(repo: Path, cfg: Config, lane: str) -> None:
    """Refuse (`TmpError`) when the lane's temp folder is already past ``[tmp].max_bytes``, naming
    the largest subfolders. The system opt-in is not ours to measure."""
    if is_system(repo, cfg):
        return
    warnings: list[str] = []
    try:
        _check(lane_dir(repo, cfg, lane), lane, int(cfg.tmp.max_bytes), warnings)
    finally:
        _say(warnings)


def _check(path: Path, lane: str, cap: int, warnings: list[str] | None = None) -> None:
    """Refuse a lane folder past ``cap`` or one whose size cannot be read at all. A folder that
    other writers (a baseline suite) change while it is measured is a best-effort figure: the
    race is said in ``warnings`` and is no refusal; an unreadable folder still is."""
    got = usage(path, tolerant=True)
    if got.skipped and not got.error and warnings is not None:
        warnings.append(_race_warning(got, f"the temp folder of lane {lane}"))
    if got.error or got.truncated or got.bytes > cap:
        named = ", ".join(f"{n} ({b} bytes)" for n, b in got.top)
        if got.error:
            held = (
                f"could not be measured: {got.error} ({got.files} files, {got.bytes} bytes "
                f"counted when it stopped), so [tmp].max_bytes {cap} cannot be admitted"
            )
        elif got.truncated:
            held = (
                f"could not be measured: the scan could not finish (more than {got.files} "
                f"files, {got.bytes} bytes counted when it stopped), so it is held past "
                f"[tmp].max_bytes {cap}"
            )
        else:
            held = f"holds {got.bytes} bytes, past [tmp].max_bytes {cap}"
        raise TmpError(
            f"the temp folder of lane {lane} {held}: largest {named or 'files'} "
            f"(`ddflow work tmp --clean` removes this lane's own leftovers; or raise the cap)"
        )


def _say(warnings: list[str]) -> None:
    """Best-effort measurement warnings, on stderr (a gate's captured output)."""
    for warning in warnings:
        sys.stderr.write(f"ddflow: warning: {warning}\n")


def ensure_room_active() -> None:
    """`ensure_room` for the lane of the open `active` scope (no scope: nothing to bound). What a
    ci scratch tree asks before it makes one, with no config of its own at hand. A best-effort
    cache measurement is said on stderr (the gate's captured output), never an error."""
    if _OPEN:
        path, cap, repo, cfg = _OPEN[-1]
        warnings: list[str] = []
        trim_cache(repo, cfg, warnings)
        try:
            _check(path, path.name, cap, warnings)
        finally:
            _say(warnings)


def report(repo: Path, cfg: Config, lane: str) -> dict[str, Any]:
    """What `ddflow work tmp` says: the root, the lane folder, its size against the cap."""
    lane_path = lane_dir(repo, cfg, lane)
    got = usage(lane_path)
    cap = int(cfg.tmp.max_bytes)
    return {
        "root": str(shared_root(repo, cfg)),
        "lane_dir": str(lane_path),
        "bytes": got.bytes,
        "files": got.files,
        "truncated": got.truncated or bool(got.error),
        "cap": cap,
        "over": bool(got.error) or got.truncated or got.bytes > cap,
        "top": [{"name": n, "bytes": b} for n, b in got.top],
        "system": is_system(repo, cfg),
    }


#: Bytes in a KiB, for the size line.
_KIB = 1024
_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human(n: int) -> str:
    """``n`` bytes as ``2.0 KiB`` (``512 B`` below a KiB)."""
    size = float(n)
    for unit in _UNITS:
        if size < _KIB or unit == _UNITS[-1]:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= _KIB
    return f"{n} B"


@dataclass(frozen=True)
class RunEnd:
    """What `finish_pytest_run` did: the run's size, what stayed and what went."""

    name: str
    bytes: int = 0
    files: int = 0
    green: bool = False
    kept: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    skipped: str = ""  #: why nothing was touched ("" when the run was handled)

    def line(self) -> str:
        """The one line a test run prints: its size and whether its directory stays."""
        n = f"{self.files} file{'s' if self.files != 1 else ''}"
        fate = "kept" if self.name in self.kept else "removed"
        tail = (
            f" ({self.skipped})"
            if self.skipped
            else f" ({'green' if self.green else 'red'}, {fate})"
        )
        return f"tmp: {self.name} holds {human(self.bytes)} in {n}{tail}"


@dataclass(frozen=True)
class ScratchRule:
    """How a ci scratch tree is recognised and judged, handed in by the caller (the ci package
    imports this module, so it cannot be imported back): its name prefix, its owner-marker
    path, and the liveness rule (True alive, False gone, None unknown)."""

    prefix: str
    marker: Callable[[Path], Path]
    alive: Callable[[Path], bool | None]


def clean_lane(
    repo: Path, lane: Path, scratch: ScratchRule, *, now: float, quiet_after_s: float
) -> tuple[list[str], list[dict[str, str]]]:
    """``(removed, kept)`` in ONE lane folder: the pytest run directories no live process owns,
    and the ci scratch trees (``scratch.prefix``) whose owner process ``scratch.alive`` reports
    GONE (False). A scratch tree is a throwaway merge a ci run made, never anyone's work. What stays
    is named with why: a live or unjudgeable owner, or a removal that failed. A run directory
    with NO owner marker (a pytest this project's conftest did not start) is only removed once
    nothing in it changed for ``quiet_after_s``: a marker's absence is not proof of a dead run.
    Bc79d8ff702."""
    removed: list[str] = []
    kept: list[dict[str, str]] = []
    if not lane.is_dir():
        return removed, kept
    runs, unreadable = _pytest_runs(lane)
    kept += [{"name": n, "why": "could not be read (permissions)"} for n in unreadable]
    for d in runs:
        name = str(d.relative_to(lane))
        if run_in_progress(d):
            kept.append({"name": name, "why": "a live pytest run owns it"})
            continue
        if not any(d.glob(RUN_MARK + "*")) and (
            quiet_after_s <= 0 or _changed_within(d, now - quiet_after_s)
        ):  # no quiet period configured: a markerless run is never judged dead
            kept.append({"name": name, "why": "no owner marker and changed recently"})
            continue
        IFS.rmtree_owned(d)
        _gone(d, name, removed, kept)
    for d in sorted(lane.glob(f"{scratch.prefix}*")):
        if not d.is_dir() or d.is_symlink():
            continue
        alive = scratch.alive(d)
        if alive is not False:
            why = "its ci run is alive" if alive else "its owner cannot be checked"
            kept.append({"name": d.name, "why": why})
            continue
        _W.git(repo, "worktree", "remove", "--force", str(d))  # registered or not
        IFS.rmtree_owned(d)
        if _gone(d, d.name, removed, kept):
            scratch.marker(d).unlink(missing_ok=True)
    _W.git(repo, "worktree", "prune")
    return removed, kept


def _changed_within(d: Path, since: float) -> bool:
    """Did anything under ``d`` change after ``since``? Unreadable counts as changed (keep)."""
    try:
        return d.lstat().st_mtime > since or any(p.lstat().st_mtime > since for p in d.rglob("*"))
    except OSError:
        return True


def _gone(d: Path, name: str, removed: list[str], kept: list[dict[str, str]]) -> bool:
    """Record ``d`` as removed only when it is really gone (a removal can fail silently)."""
    if d.exists() or d.is_symlink():
        kept.append({"name": name, "why": "could not be removed (permissions or I/O)"})
        return False
    removed.append(name)
    return True


def _pytest_runs(lane_path: Path) -> tuple[list[Path], list[str]]:
    """``(every pytest run directory, the pytest-of-* folders that could not be listed)`` in one
    lane folder: an unreadable folder is named, never a reason to stop the whole clean."""
    out: list[Path] = []
    unreadable: list[str] = []
    for base in sorted(Path(lane_path).glob("pytest-of-*")):
        if base.is_symlink() or not base.is_dir():
            continue
        try:
            children = sorted(base.iterdir())
        except FileNotFoundError:
            continue  # removed meanwhile (another clean): nothing left to name
        except OSError:
            unreadable.append(base.name)
            continue
        out += [
            d for d in children if _RUN_DIR.fullmatch(d.name) and d.is_dir() and not d.is_symlink()
        ]
    return out, unreadable


#: The marker a running pytest leaves in its own base temp: ``.run-<pid>``.
RUN_MARK = ".run-"


def run_in_progress(run_dir: Path) -> bool:
    """True when a pytest that is still alive owns ``run_dir`` (a ``.run-<pid>`` marker of a live
    process, read from /proc; where /proc is absent every marker counts as alive: nothing a
    concurrent run uses is ever removed, the collision of B4bb3c23c45)."""
    for mark in Path(run_dir).glob(RUN_MARK + "*"):
        pid = mark.name[len(RUN_MARK) :]
        if pid.isdigit() and (Path(f"/proc/{pid}").exists() or not Path("/proc/self").exists()):
            return True
    return False


def _under(path: Path, root: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except OSError:
        return False


def finish_pytest_run(repo: Path, cfg: Config, current: Path, *, green: bool, now: float) -> RunEnd:
    """The end of a pytest run whose base temp is ``current`` (``<lane>/pytest-of-<user>/pytest-N``):
    a green run's directory is removed at once, a red run's stays within ``[tmp].pytest_keep``
    slots (newest first) and ``[tmp].keep_failed_hours``; the older run directories go. Only
    directories named ``pytest-<N>`` below a ``pytest-of-<user>`` folder of the project's temp root
    are touched: a base temp anywhere else (the system temp) is only measured."""
    current = Path(current)
    got = usage(current)
    if got.error:
        return RunEnd(
            current.name,
            got.bytes,
            got.files,
            green,
            skipped=f"could not be measured: {got.error}",
        )
    shared = shared_root(repo, cfg)
    if not _RUN_DIR.fullmatch(current.name) or not _under(current, shared) or is_system(repo, cfg):
        return RunEnd(
            current.name, got.bytes, got.files, green, skipped="not in the project's temp folder"
        )
    keep = int(cfg.tmp.pytest_keep)
    horizon = now - int(cfg.tmp.keep_failed_hours) * 3600.0
    runs = []
    for d in current.parent.iterdir():
        if _RUN_DIR.fullmatch(d.name) and d.is_dir() and not d.is_symlink():
            try:
                runs.append((d != current, -d.stat().st_mtime, d.name, d))
            except OSError:
                continue
    kept: list[str] = []
    removed: list[str] = []
    for is_old, neg_mtime, _name, d in sorted(runs, key=lambda t: t[:3]):
        if is_old and run_in_progress(d):
            continue  # a concurrent run of this lane: its directory is not ours to judge
        fresh = (not is_old) or -neg_mtime >= horizon  # the run that just ended is never "stale"
        stays = fresh and len(kept) < keep and not (not is_old and green)
        if stays:
            kept.append(d.name)
        else:
            IFS.rmtree_owned(d)
            removed.append(d.name)
    return RunEnd(current.name, got.bytes, got.files, green, tuple(kept), tuple(removed))


#: errno of a directory another writer refilled (or replaced) while it was being removed.
_REFILLED = (errno.ENOTEMPTY, errno.EEXIST, errno.EISDIR, errno.ENOTDIR, errno.EBUSY)


def _race_warning(got: Usage, what: str = "the temporary cache") -> str:
    return (
        f"{what} changed while it was measured ({got.skipped} entries vanished or "
        f"changed; the {got.files} files counted, {got.bytes} bytes, are a best-effort figure)"
    )


def trim_cache(repo: Path, cfg: Config, warnings: list[str] | None = None) -> int:
    """Empty ``<root>/cache`` (the package caches that moved into the project) when it holds more
    than ``[tmp].cache_max_bytes``; the bytes freed. A cache is regenerable, so past its cap it is
    emptied, never a reason to refuse work. Nothing with the caches off or on the system temp.

    Other lanes write the cache while it is measured, so the measurement is best effort: entries
    that vanish or listings that change are skipped and said in ``warnings`` (when given), never an
    error. A cache that cannot be read at all still raises `TmpError`: its bound is then unknown."""
    if not cfg.tmp.cache_in_project or is_system(repo, cfg):
        return 0
    cache = shared_root(repo, cfg) / "cache"
    got = usage(cache, tolerant=True)
    if got.error:
        raise TmpError(f"the temporary cache could not be measured: {got.error}")
    if got.skipped and warnings is not None:
        warnings.append(_race_warning(got))
    if not got.truncated and got.bytes <= int(cfg.tmp.cache_max_bytes):
        return 0
    try:
        children = sorted(cache.iterdir())
    except FileNotFoundError:
        return got.bytes
    hard: OSError | None = None
    for child in children:
        try:
            IFS.rmtree_owned(child) if child.is_dir() and not child.is_symlink() else child.unlink(
                missing_ok=True
            )
        except FileNotFoundError:
            continue  # another lane removed it first: the aim is reached
        except OSError as exc:
            if exc.errno not in _REFILLED:  # not a race (permissions, read-only): visible, below
                hard = hard or exc
            elif (
                warnings is not None
            ):  # a writer refilled it while it was emptied: trimmed next run
                warnings.append(f"the temporary cache could not be fully emptied ({exc.strerror})")
    if hard is not None:  # after every child was tried, so one bad child never spares the rest
        raise TmpError(f"the temporary cache could not be emptied: {hard.strerror}") from hard
    return got.bytes
