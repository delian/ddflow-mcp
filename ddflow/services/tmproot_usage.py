"""Split from `tmproot` to keep each module under the size ratchet; `tmproot` re-exports these names."""

from __future__ import annotations

import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Most files `usage` counts before it says "at least".
SCAN_MAX_FILES = 200_000


#: Largest subfolders a refusal names.
TOP_NAMED = 3


#: TempPathFactory's run, xdist-worker and per-test directory grammar.
_RUN_DIR = re.compile(r"pytest-\d+")


_WORKER_DIR = re.compile(r"popen-gw\d+")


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


def _race_warning(got: Usage, what: str = "the temporary cache") -> str:
    return (
        f"{what} changed while it was measured ({got.skipped} entries vanished or "
        f"changed; the {got.files} files counted, {got.bytes} bytes, are a best-effort figure)"
    )


def counted(entries: Iterator[Path], each: Callable[[], None]) -> Iterator[Path]:
    """``entries``, with ``each`` called at every one."""
    for entry in entries:
        each()
        yield entry


def _pytest_runs(
    lane_path: Path, each: Callable[[], None] = lambda: None
) -> tuple[list[Path], list[str]]:
    """``(every pytest run directory, the pytest-of-* folders that could not be listed)`` in one
    lane folder: an unreadable folder is named, never a reason to stop the whole clean. ``each`` is
    called at every entry looked at."""
    out: list[Path] = []
    unreadable: list[str] = []
    try:
        entries = sorted(counted(Path(lane_path).iterdir(), each))
    except FileNotFoundError:  # no such lane folder
        return [], []
    except OSError:  # there may be a run in it: nobody can say
        return [], [Path(lane_path).name]
    for base in (e for e in entries if e.name.startswith("pytest-of-")):
        try:
            if not is_folder(base):
                continue
            children = sorted(counted(base.iterdir(), each))
            out += [d for d in children if _RUN_DIR.fullmatch(d.name) and is_folder(d)]
        except FileNotFoundError:
            continue  # removed meanwhile (another clean): nothing left to name
        except OSError:
            unreadable.append(base.name)
    return out, unreadable


def is_folder(d: Path) -> bool:
    """A folder, and no link to one. `Path.is_dir` says no when it may not ask; this raises."""
    try:
        return stat.S_ISDIR(d.lstat().st_mode)
    except FileNotFoundError:  # it has gone meanwhile
        return False


#: The marker a running pytest leaves in its own base temp: ``.run-<pid>``.
RUN_MARK = ".run-"


def run_marks(run: Path, each: Callable[[], None]) -> list[Path]:
    """The owner markers of the pytest ``run``. ``each`` is called at every entry beside them."""
    return [e for e in counted(run.iterdir(), each) if e.name.startswith(RUN_MARK)]


def run_in_progress(run_dir: Path, marks: list[Path] | None = None) -> bool:
    """True when a pytest that is still alive owns ``run_dir`` (a ``.run-<pid>`` marker of a live
    process, read from /proc; where /proc is absent every marker counts as alive: nothing a
    concurrent run uses is ever removed, the collision of B4bb3c23c45). ``marks``: its markers, when
    they are known."""
    for mark in Path(run_dir).glob(RUN_MARK + "*") if marks is None else marks:
        pid = mark.name[len(RUN_MARK) :]
        if pid.isdigit() and (Path(f"/proc/{pid}").exists() or not Path("/proc/self").exists()):
            return True
    return False


class NotOurs(OSError):
    """Something in a tree belongs to another user; the message is its path in the tree."""


def look(
    d: Path, since: float, now: float, each: Callable[[], None], mine: int | None = None
) -> int | None:
    """The bytes under ``d``, or None when anything there changed after ``since``. A file dated after
    ``now`` (a test's) is judged by the system's own record of its last change. ``each`` is called at each
    entry; what it raises ends the look. `OSError` when anything there cannot be read: never passed over,
    as a glob does. `NotOurs` at the first entry of another user than ``mine`` (None: nobody asks)."""
    held, todo = 0, [d]
    while todo:
        p = todo.pop()
        each()
        st = p.lstat()
        if mine is not None and st.st_uid != mine:
            raise NotOurs(str(p.relative_to(d)))
        if (st.st_mtime if st.st_mtime <= now else st.st_ctime) > since:
            return None
        if stat.S_ISDIR(st.st_mode):
            todo += counted(p.iterdir(), each)
        else:
            held += st.st_size
    return held
