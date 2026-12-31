"""What a lane's temp folder may lose: the test runs and ci scratch trees that nothing owns any more.

One rule for every caller: a lane that cleans its own folder (`clean_lane`: `ddflow work tmp --clean`, a
lane over its cap) and the sweep over the folders of ended lanes (`tmpsweep`). `tmproot` re-exports it."""

from __future__ import annotations

import contextlib
import math
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..adapters import fs
from ..adapters.entropy import DEFAULT as ENTROPY
from ..infra import fsio as IFS
from ..infra import worktree as _W
from .tmpcache import TooMuch
from .tmproot_usage import _RUN_DIR, _pytest_runs, counted, is_folder, run_in_progress, run_marks

#: What a run is renamed to, in its lane's folder, before it is removed: a removal that was cut short is
#: known by it, and the next clean finishes it.
GONE = "ddflow-gone."
_GONE_NAME = re.compile(re.escape(GONE) + r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


#: Why something stays that nobody could judge.
UNREADABLE = "could not be read (permissions)"
OWNED = "a live pytest run owns it"
RECENT = "no owner marker and changed recently"


@dataclass(frozen=True)
class ScratchRule:
    """How a ci scratch tree is recognised and judged, handed in by the caller (the ci package
    imports this module, so it cannot be imported back): its name prefix, its owner-marker
    path, and the liveness rule (True alive, False gone, None unknown)."""

    prefix: str
    marker: Callable[[Path], Path]
    alive: Callable[[Path], bool | None]


@dataclass(frozen=True)
class Left:
    """One test run or scratch tree in a lane's folder: ``why`` it stays, "" when it may go."""

    path: Path
    name: str
    why: str = ""
    size: int | None = None  #: bytes, when judging it has counted them
    unseen: bool = False  #: there was no time to look through it
    quiet_since: float = 0.0  #: of a run without an owner: nothing in it changed after this


@dataclass(frozen=True)
class Listed:
    """What there is to judge in a lane's folder: the pytest runs with their owner markers, the scratch
    trees, what a removal left half done, and the names of what could not be listed."""

    runs: list[tuple[Path, list[Path] | None]]  #: None: its markers cannot be read
    trees: list[Path]
    half_removed: list[Path]
    unreadable: list[str]

    def __bool__(self) -> bool:
        return any((self.runs, self.trees, self.half_removed, self.unreadable))


def list_lane(lane: Path, scratch: ScratchRule, each: Callable[[], None] = lambda: None) -> Listed:
    """``each`` is called at every entry; what it raises ends the listing. No link is followed."""
    if lane.is_symlink() or not lane.is_dir():
        return Listed([], [], [], [])
    runs, unreadable = _pytest_runs(lane, each)
    trees, half = [], []
    try:
        for d in sorted(counted(lane.iterdir(), each)):
            to = trees if d.name.startswith(scratch.prefix) else half
            if (to is trees or _GONE_NAME.fullmatch(d.name)) and is_folder(d):
                to.append(d)
    except FileNotFoundError:  # it has gone meanwhile
        pass
    except OSError:
        unreadable = sorted({*unreadable, lane.name})
    return Listed([(d, _marks(d, each)) for d in runs], trees, half, unreadable)


def _marks(run: Path, each: Callable[[], None]) -> list[Path] | None:
    try:
        return run_marks(run, each)
    except OSError:
        return None


def look(d: Path, since: float, now: float, each: Callable[[], None]) -> int | None:
    """The bytes under ``d``, or None when anything there changed after ``since``. A file dated after
    ``now`` (a test's) is judged by the system's own record of its last change. ``each`` is called at each
    entry; what it raises ends the look. `OSError` when anything there cannot be read: never passed over,
    as a glob does."""
    held, todo = 0, [d]
    while todo:
        p = todo.pop()
        each()
        st = p.lstat()
        if (st.st_mtime if st.st_mtime <= now else st.st_ctime) > since:
            return None
        if stat.S_ISDIR(st.st_mode):
            todo += counted(p.iterdir(), each)
        else:
            held += st.st_size
    return held


def leftovers(
    lane: Path,
    scratch: ScratchRule,
    *,
    now: float,
    quiet_after_s: float,
    each: Callable[[], None] = lambda: None,
    listed: Listed | None = None,
) -> Iterator[Left]:
    """The test runs and ci scratch trees in ONE lane folder, each judged when it is asked for: a caller
    that removes one does so right after the look at it. A pytest run may go when no live process owns
    it, a scratch tree (a throwaway merge a ci run made, never anyone's work) when its owner is GONE.
    A run with NO owner marker (a pytest this project's conftest did not start) may go once nothing
    in it changed for ``quiet_after_s``: a marker's absence is not proof of a dead run. ``each`` may
    end that look by raising `TooMuch`: then nobody can say, and the run stays. ``listed``: what is in
    the folder, when that is known already. Bc79d8ff702."""
    listed = list_lane(lane, scratch) if listed is None else listed
    for d in listed.half_removed:  # judged before it got this name
        yield Left(d, d.name)
    for n in listed.unreadable:
        yield Left(lane / n, n, UNREADABLE)
    for d, marks in listed.runs:
        yield _judged(d, marks, str(d.relative_to(lane)), now, quiet_after_s, each)
    for d in listed.trees:
        alive = scratch.alive(d)
        why = "its ci run is alive" if alive else "its owner cannot be checked"
        yield Left(d, d.name, "" if alive is False else why)


def _judged(
    d: Path,
    marks: list[Path] | None,
    name: str,
    now: float,
    quiet_after_s: float,
    each: Callable[[], None],
) -> Left:
    if marks is None:
        return Left(d, name, UNREADABLE)
    if run_in_progress(d, marks):
        return Left(d, name, OWNED)
    if marks:
        return Left(d, name)
    recent, since = Left(d, name, RECENT), now - quiet_after_s
    if quiet_after_s <= 0:  # no quiet period configured: a markerless run is never judged dead
        return recent
    try:
        size = look(d, since, now, each)
    except TooMuch:
        return Left(d, name, "no owner marker, and not looked through: no time left", unseen=True)
    except OSError:
        return Left(d, name, f"no owner marker, and {UNREADABLE}")
    return recent if size is None else Left(d, name, size=size, quiet_since=since)


def size_of(left: Left, each: Callable[[], None]) -> int | None:
    """The bytes ``left`` holds, None when it cannot be read; `TooMuch` when ``each`` raises it."""
    try:
        return look(left.path, math.inf, math.inf, each) if left.size is None else left.size
    except OSError:
        return None


def in_use(left: Left) -> str:
    """Why ``left``, which might go when it was judged, stays now: a run is asked once more right before it is
    removed. An owner may have come since the folder was listed; and one without an owner may have begun
    again while its files were looked through, which can take minutes. That shows in the run's folder or
    in one directly in it, where a new test has its own. "" when it may go."""
    if not _RUN_DIR.fullmatch(left.path.name):
        return ""  # a scratch tree is judged at its turn, what is half removed has no owner
    marks = _marks(left.path, lambda: None)
    if marks is None:
        return UNREADABLE if _there(left.path) else ""
    if run_in_progress(left.path, marks):
        return OWNED
    try:
        top = [] if marks else [left.path, *left.path.iterdir()]
        return RECENT if any(p.lstat().st_ctime > left.quiet_since for p in top) else ""
    except OSError:  # something in it went or came at this moment
        return RECENT if _there(left.path) else ""


def remove(repo: Path, lane: Path, left: Left, scratch: ScratchRule) -> str:
    """Remove ``left``; "" when it is really gone (a removal can fail silently), else the name of what is
    left of it. A run gets another name first, in one step: half removed under its own it would count as
    changed a moment ago."""
    d = left.path
    if d.parent == lane and d.name.startswith(scratch.prefix):
        _W.git(repo, "worktree", "remove", "--force", str(d))  # registered or not
        IFS.rmtree_owned(d)
        if _there(d):
            return left.name
        # the tree is gone: an owner file that stays is about nothing
        with contextlib.suppress(OSError):
            scratch.marker(d).unlink(missing_ok=True)
        return ""
    if not _GONE_NAME.fullmatch(d.name):
        gone = lane / f"{GONE}{ENTROPY.uuid4()}"
        try:
            fs.DEFAULT.replace_path(d, gone)
        except FileNotFoundError:  # another clean took it
            return ""
        except OSError:
            return left.name
        d = gone
    IFS.rmtree_owned(d)
    return d.name if _there(d) else ""


def _there(d: Path) -> bool:
    return d.exists() or d.is_symlink()


#: Why something that may go is still there.
NOT_REMOVED = "could not be removed (permissions or I/O)"


def clean_lane(
    repo: Path, lane: Path, scratch: ScratchRule, *, now: float, quiet_after_s: float
) -> tuple[list[str], list[dict[str, str]]]:
    """``(removed, kept)`` in ONE lane folder, by the rule of `leftovers`. What stays is named with why: a
    live or unjudgeable owner, or a removal that failed."""
    removed: list[str] = []
    kept: list[dict[str, str]] = []
    if not lane.is_dir():
        return removed, kept
    for left in leftovers(lane, scratch, now=now, quiet_after_s=quiet_after_s):
        if why := left.why or in_use(left):
            kept.append({"name": left.name, "why": why})
        elif stays := remove(repo, lane, left, scratch):
            kept.append({"name": stays, "why": NOT_REMOVED})
        else:
            removed.append(left.name)
    _W.git(repo, "worktree", "prune")
    return removed, kept
