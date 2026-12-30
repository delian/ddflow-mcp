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
* `env_for` is the environment of a child started for ANOTHER lane: its own folder, not the launcher's.
* `socket_dir` is a short per-lane folder for Unix sockets (a path is at most 107 bytes); it fails
  closed, naming the length, rather than hand back a path `bind` would refuse.
* `tmpspill` holds the harness tool-output spill contract (extra variables, report, bounded trim).
* `ensure_room` / `report` bound a lane's folder by ``[tmp].max_bytes``.
"""

from __future__ import annotations

import contextlib
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..adapters.unreviewed import UnreviewedWrite
from ..config import Config
from ..infra import fsio as IFS
from ..infra import worktree as _W
from . import tmpcache as TC
from . import tmpspill as TS
from .tmproot_usage import (  # noqa: F401 -- re-exported: callers keep importing these from `tmproot`
    _RUN_DIR,
    _WORKER_DIR,
    SCAN_MAX_FILES,
    TOP_NAMED,
    Usage,
    _AliasedInvocation,
    _Budget,
    _directory_entries,
    _directory_version,
    _entry_stat,
    _pytest_current_alias,
    _pytest_invocation,
    _Race,
    _race_warning,
    _read_error,
    _real_root_stat,
    _require_same_root,
    _tolerant_entries,
    usage,
)

#: The AF_UNIX `sun_path` limit on Linux, bytes (108 with the NUL).
SOCKET_PATH_MAX = 107
#: Bytes a socket file name may need below the socket dir (``ddflow-<12 hex>.sock`` and slack).
SOCKET_NAME_ROOM = 20
#: Longest lane folder name; a longer lane name is cut and given a short hash.
LANE_NAME_MAX = 48
_LANE_OK = re.compile(r"[^A-Za-z0-9._-]+")
#: The most a look for an unmarked test run may take, in seconds and files; how long "could not tell" stands.
LOOK_S, LOOK_ENTRIES, LOOK_AGAIN_S = 5.0, SCAN_MAX_FILES, 3600.0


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
    inside the project, so harness and tool-output spill lands in the lane root. The folder is made
    private before export; ``create=False`` is for a caller that made it. Empty for the system opt-in."""
    if is_system(repo, cfg):
        return {}
    lane_path = lane_dir(repo, cfg, lane, create=create)
    env = {
        "TMPDIR": str(lane_path),
        "TMP": str(lane_path),
        "TEMP": str(lane_path),
        "PYTEST_DEBUG_TEMPROOT": str(lane_path),
    }
    env.update(TS.env_names(cfg, str(lane_path)))
    if cfg.tmp.cache_in_project:
        cache = shared_root(repo, cfg) / "cache"
        env["UV_CACHE_DIR"] = str(cache / "uv")
        env["XDG_CACHE_HOME"] = str(cache / "xdg")
    return env


def lane_env(repo: Path, cfg: Config, lane: str) -> dict[str, str]:
    """`env_for` for a lane about to LAUNCH: refused (`TmpError`) when its folder is over the cap,
    otherwise made, so the child finds it."""
    trim_cache(repo, cfg)
    is_system(repo, cfg) or TS.trim(lane_dir(repo, cfg, lane), cfg)
    ensure_room(repo, cfg, lane)
    return env_for(repo, cfg, lane, create=True)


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


def _check(
    path: Path,
    lane: str,
    cap: int,
    warnings: list[str] | None = None,
    allowance: Callable[[], int] | None = None,
) -> None:
    """Refuse a lane folder past ``cap`` or one whose size cannot be read at all. A folder that
    other writers (a baseline suite) change while it is measured is a best-effort figure: the
    race is said in ``warnings`` and is no refusal; an unreadable folder still is."""
    got = usage(path, tolerant=True)
    if allowance is not None:  # read AFTER the measure: a live run that grew meanwhile only helps
        cap += allowance()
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


def ensure_room_active(scratch: ScratchRule | None = None) -> None:
    """`ensure_room` for the lane of the open `active` scope (no scope: nothing to bound). What a
    ci scratch tree asks before it makes one, with no config of its own at hand. A best-effort
    cache measurement is said on stderr (the gate's captured output), never an error.

    With ``scratch`` a refusal first reaps what no live process owns (`reap_dead`) and measures
    again, so the cap refuses live usage only, never the leftovers of a killed run."""
    if _OPEN:
        path, cap, repo, cfg = _OPEN[-1]
        warnings: list[str] = []
        trim_cache(repo, cfg, warnings)
        try:
            try:
                _check(path, path.name, cap, warnings)
            except TmpError:
                if scratch is None:
                    raise
                _make_room(repo, cfg, path, cap, scratch, warnings)
        finally:
            _say(warnings)


def _make_room(
    repo: Path, cfg: Config, lane: Path, cap: int, scratch: ScratchRule, warnings: list[str]
) -> None:
    """The cap refuses what nothing is using. In order, until the lane fits: (1) reap what no live
    process owns; (2) do not count what a LIVE run owns (its pytest directory, its ci scratch
    tree): a whole-suite run's own scratch (~5.5 GB) is that run's budget, never a reason to
    refuse the probe or retry that follows it; (3) shed the red pytest runs kept for a post-mortem
    (`[tmp].pytest_keep`): the cap outranks retention. Raises the last `TmpError` when it still
    does not fit (B-control-lane-tmp-regrows-over-cap)."""
    reap_dead(repo, cfg, lane, scratch)
    live = lambda: _live_bytes(lane, scratch)  # noqa: E731 -- read after each measure
    try:
        return _check(lane, lane.name, cap, warnings, allowance=live)
    except TmpError:
        pass
    shed_kept_runs(repo, cfg, lane)
    try:
        _check(lane, lane.name, cap, warnings, allowance=live)
    except TmpError:  # once more, fresh: a live run that ended between the measure and the
        _check(lane, lane.name, cap, warnings, allowance=live)  # allowance made them disagree


def _live_bytes(lane: Path, scratch: ScratchRule) -> int:
    """Bytes held by what a live process owns in ``lane``: pytest runs in progress and ci scratch
    trees whose owner is alive or unjudgeable (never a tree known to be dead)."""
    total = 0
    runs, _unreadable = _pytest_runs(lane)
    for d in runs:
        if run_in_progress(d):
            total += usage(d, tolerant=True).bytes
    for d in lane.glob(f"{scratch.prefix}*"):
        if d.is_dir() and not d.is_symlink() and scratch.alive(d) is not False:
            total += usage(d, tolerant=True).bytes
    return total


def shed_kept_runs(repo: Path, cfg: Config, lane: Path) -> list[str]:
    """Remove the pytest runs of ``lane`` no live process owns, kept for a post-mortem (red runs,
    `[tmp].pytest_keep`): a lane over its cap gives them up. Never raises; the names removed."""
    if is_system(repo, cfg):
        return []
    removed: list[str] = []
    try:
        runs, _unreadable = _pytest_runs(lane)
        for d in runs:
            if not run_in_progress(d):
                IFS.rmtree_owned(d)
                if not d.exists():
                    removed.append(str(d.relative_to(lane)))
    except (OSError, ValueError):
        pass
    return removed


def reap_dead_active(scratch: ScratchRule) -> list[str]:
    """`reap_dead` for the lane of the open `active` scope: what a ci run does when it ends, by
    any path (green, red, timed out), so a killed test process leaves nothing behind."""
    if not _OPEN:
        return []
    path, _cap, repo, cfg = _OPEN[-1]
    return reap_dead(repo, cfg, path, scratch)


def reap_dead(repo: Path, cfg: Config, lane: Path, scratch: ScratchRule) -> list[str]:
    """Remove from ``lane`` the pytest runs and ci scratch trees whose owner process is dead
    (`clean_lane`: a live or unjudgeable owner is kept); the names removed. Never raises: a
    reaper that fails leaves the folder for the cap check to judge."""
    if is_system(repo, cfg):
        return []
    try:
        removed, _kept = clean_lane(
            repo,
            lane,
            scratch,
            now=CLOCK.wall(),
            quiet_after_s=int(cfg.tmp.keep_failed_hours) * 3600.0,
        )
    except (OSError, ValueError):
        return []
    return removed


def report(repo: Path, cfg: Config, lane: str) -> dict[str, Any]:
    """What `ddflow work tmp` says: the root, the lane folder, its size against the cap."""
    lane_path = lane_dir(repo, cfg, lane)
    got = usage(lane_path, tolerant=True)  # live runs write it: a vanished entry is no failure
    cap = int(cfg.tmp.max_bytes)
    unmeasured = got.error or (
        "the scan could not finish (too many files)" if got.truncated else ""
    )
    return {
        "root": str(shared_root(repo, cfg)),
        "lane_dir": str(lane_path),
        "bytes": got.bytes,
        "files": got.files,
        "truncated": got.truncated or bool(got.error),
        "cap": cap,
        # bytes counted before a failure are a lower bound; the file guard also proves "over"
        "over": got.bytes > cap or got.truncated,
        "unmeasured": unmeasured,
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


def _changed_within(d: Path, since: float, each: Callable[[], None] = lambda: None) -> bool:
    """Did anything under ``d`` change after ``since``? Unreadable counts as changed (keep). A file
    dated in the future (a test's) is judged by the system's own record of its last change. ``each`` is
    called at each entry; what it raises ends the look."""
    now = CLOCK.wall()

    def changed(p: Path) -> bool:
        each()
        st = p.lstat()
        return (st.st_mtime if st.st_mtime <= now else st.st_ctime) > since

    try:
        return changed(d) or any(changed(p) for p in d.rglob("*"))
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


def _cache_kept(cache: Path, held: int, since: float) -> str:
    """Why a cache of ``held`` bytes, past its cap, is not emptied now ("" when it is). Runs that name
    their owner are asked first; then the files of unmarked ones (another project's pytest) are."""
    unmarked: list[Path] = []

    def live(lane: Path) -> list[str]:
        runs, unreadable = _pytest_runs(lane)
        unmarked.extend(d for d in runs if not any(d.glob(RUN_MARK + "*")))
        return [*(d.name for d in runs if run_in_progress(d)), *unreadable]

    said = f"the temporary cache holds {held} bytes, past [tmp].cache_max_bytes, and is kept"
    try:
        user = TC.user_of(cache.parent, live) or TC.newest_user(
            unmarked, lambda run, each: _changed_within(run, since, each), LOOK_S, LOOK_ENTRIES
        )
    except TC.TooMuch:
        return TC.could_not_tell(cache.parent, said, len(unmarked), LOOK_S, CLOCK.wall())
    return user and f"{said} while a run uses it ({user})"


#: A branch's own copy of ddflow may not write to the real project (`adapters.unreviewed`).
_NOT_OURS = "the temporary cache is left as it is: the next run of the installed ddflow empties it"


def _cache_taken(cache: Path, held: int, cfg: Config) -> str:
    """Take the caches out of use; why they are not ("" when they are). A ci run leaves its marker under
    the same lock."""
    # a run that changed nothing for as long as a whole ci may take has ended
    quiet_s = float(cfg.ci.timeout_s) or cfg.tmp.keep_failed_hours * 3600.0
    wait_s = float(cfg.lease.acquire_timeout_s)
    try:
        with TC.door(cache.parent, wait_s):
            began = CLOCK.monotonic()
            kept = _cache_kept(cache, held, CLOCK.wall() - quiet_s)
            if not kept and CLOCK.monotonic() - began >= wait_s:
                return "the temporary cache is kept: looking for runs that use it took too long"
            if not kept:
                TC.set_aside(cache)
            return kept
    except fsio.LockTimeout:
        return "the temporary cache is past [tmp].cache_max_bytes; another command is at it now"
    except UnreviewedWrite:
        return _NOT_OURS
    except OSError as exc:
        why = exc.strerror or exc
        raise TmpError(f"the temporary cache could not be emptied: {why}") from exc


@contextlib.contextmanager
def before_the_caches_move() -> Iterator[None]:
    """For the marker of a run in the open `active` scope: it is left before the shared caches are looked at
    and moved, or after. A lock that cannot be had holds no run up."""
    if not _OPEN:
        yield
        return
    path, _cap, _repo, cfg = _OPEN[-1]
    with contextlib.ExitStack() as held:
        with contextlib.suppress(OSError, fsio.LockTimeout):
            held.enter_context(TC.door(path.parent, float(cfg.lease.acquire_timeout_s)))
        yield


def trim_cache(repo: Path, cfg: Config, warnings: list[str] | None = None) -> int:
    """Empty ``<root>/cache`` (the package caches that moved into the project) when it holds more
    than ``[tmp].cache_max_bytes``; the bytes freed. A cache is regenerable, so past its cap it is
    emptied, never a reason to refuse work -- but not under a ci or test run of any lane, which has its
    tools in it (`tmpcache`): it is then kept, said in ``warnings``, and emptied by the next call that
    finds none. Nothing with the caches off or on the system temp.

    Other lanes write the cache while it is measured, so the measurement is best effort: entries
    that vanish or listings that change are skipped and said in ``warnings`` (when given), never an
    error. A cache that cannot be read at all still raises `TmpError`: its bound is then unknown.

    A look that could not tell in time keeps the cache and is not done again for `LOOK_AGAIN_S`."""
    if not cfg.tmp.cache_in_project or is_system(repo, cfg):
        return 0
    cache = shared_root(repo, cfg) / "cache"
    if why := TC.remembered(cache.parent, CLOCK.wall(), LOOK_AGAIN_S):
        if warnings is not None:
            warnings.append(why)
        return 0
    got = usage(cache, tolerant=True)
    if got.error:
        raise TmpError(f"the temporary cache could not be measured: {got.error}")
    if got.skipped and warnings is not None:
        warnings.append(_race_warning(got))
    freed = 0
    if got.truncated or got.bytes > int(cfg.tmp.cache_max_bytes):
        kept = _cache_taken(cache, got.bytes, cfg)
        if kept and warnings is not None:
            warnings.append(kept)
        freed = 0 if kept else got.bytes
    hard = TC.remove(cache, warnings)
    if isinstance(hard, UnreviewedWrite):
        if warnings is not None and _NOT_OURS not in warnings:
            warnings.append(_NOT_OURS)
    elif hard is not None:  # after every child was tried, so one bad child never spares the rest
        raise TmpError(f"the temporary cache could not be emptied: {hard.strerror}") from hard
    return freed
