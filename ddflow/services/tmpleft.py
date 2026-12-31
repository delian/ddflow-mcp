"""What a lane's temp folder may lose: the test runs and ci scratch trees that nothing owns any more.

One rule for every caller: a lane that cleans its own folder (`clean_lane`: `ddflow work tmp --clean`, a
lane over its cap) and the sweep over the folders of ended lanes (`tmpsweep`). `tmproot` re-exports it."""

from __future__ import annotations

import contextlib
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..adapters import fs
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.entropy import DEFAULT as ENTROPY
from ..infra import fsio as IFS
from ..infra import worktree as _W
from .tmpcache import TooMuch
from .tmproot import ScratchRule
from .tmproot_usage import (
    _RUN_DIR,
    NotOurs,
    _pytest_runs,
    counted,
    is_folder,
    look,
    run_in_progress,
    run_marks,
)

#: What a run is renamed to, in its lane's folder, before it is removed: a removal that was cut short is
#: known by it, and the next clean finishes it.
GONE = "ddflow-gone."
#: What it is called before that, while it is out of reach and judged for the last time (`_taken`).
HELD = "ddflow-held."
_ID = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_GONE_NAME, _HELD_NAME = (re.compile(re.escape(name) + _ID) for name in (GONE, HELD))


#: Why something stays that nobody could judge.
UNREADABLE = "could not be read (permissions)"
OWNED = "a live pytest run owns it"
FOREIGN = "it holds something of another user"
RECENT = "no owner marker and changed recently"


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
            if _HELD_NAME.fullmatch(d.name) and is_folder(d):
                runs.append(
                    d
                )  # a pass ended before it had judged this run: it is one like any other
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
    the folder, when that is known already. Bc79d8ff702.

    A run whose owner is known to be gone, and a scratch tree, are not looked through at all: that would be a
    walk through millions of files for a case that only a process of another user in our own folders could
    make. So something of another user is noticed in a run without an owner marker, where the look is made
    anyway, and not in these (decided 2026-12-31, TMP-sweep-foreign-file)."""
    listed = list_lane(lane, scratch) if listed is None else listed
    for d in listed.half_removed:  # judged before it got this name
        yield Left(d, d.name)
    for n in listed.unreadable:
        yield Left(lane / n, n, UNREADABLE)
    for d, marks in listed.runs:
        yield _judged(lane, d, marks, now, quiet_after_s, each)
    for d in listed.trees:
        alive = scratch.alive(d)
        why = "its ci run is alive" if alive else "its owner cannot be checked"
        yield Left(d, d.name, "" if alive is False else why)


def _judged(
    lane: Path,
    d: Path,
    marks: list[Path] | None,
    now: float,
    quiet_after_s: float,
    each: Callable[[], None],
) -> Left:
    name = str(d.relative_to(lane))
    if marks is None:
        return Left(d, name, UNREADABLE)
    if run_in_progress(d, marks):
        return Left(d, name, OWNED)
    if marks:
        return Left(d, name)  # not looked through, on purpose: see `leftovers`
    recent, since = Left(d, name, RECENT), now - quiet_after_s
    if quiet_after_s <= 0:  # no quiet period configured: a markerless run is never judged dead
        return recent
    try:
        size = look(d, since, now, each, lane.lstat().st_uid)  # the lane's folder is ours
    except TooMuch:
        return Left(d, name, "no owner marker, and not looked through: no time left", unseen=True)
    except NotOurs as exc:
        return Left(d, name, f"{FOREIGN}: {exc}")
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
    """Why a run stays that might go when it was judged: an owner has come since the folder was listed. A
    quick question, asked before the run is touched at all. "" when it may go."""
    if not _is_run(left.path):
        return ""  # a scratch tree is judged at its turn, what is half removed has no owner
    marks = _marks(left.path, lambda: None)
    if marks is None:
        return UNREADABLE if _there(left.path) else ""
    return OWNED if run_in_progress(left.path, marks) else ""


def remove(
    repo: Path,
    lane: Path,
    left: Left,
    scratch: ScratchRule,
    each: Callable[[], None] = lambda: None,
    last: Callable[[], str] = lambda: "",
) -> Left | None:
    """Remove ``left``: None when it is really gone (a removal can fail silently), else what is there now,
    under the name it has now, with why. ``each`` as in `leftovers`; what it raises leaves the run where
    it was. ``last`` is asked after the last look at a run, which can take minutes: why it stays."""
    d = left.path
    if d.parent == lane and d.name.startswith(scratch.prefix):
        _W.git(repo, "worktree", "remove", "--force", str(d))  # registered or not
        IFS.rmtree_owned(d)
        if _there(d):
            return Left(d, left.name, NOT_REMOVED)
        # the tree is gone: an owner file that stays is about nothing
        with contextlib.suppress(OSError):
            scratch.marker(d).unlink(missing_ok=True)
        return None
    if not _GONE_NAME.fullmatch(d.name):
        held, gone = (lane / f"{name}{ENTROPY.uuid4()}" for name in (HELD, GONE))
        try:
            fs.DEFAULT.replace_path(d, held)
        except FileNotFoundError:  # another clean took it
            return None
        except OSError:
            return Left(d, left.name, NOT_REMOVED)
        if stays := _judged_held(held, left, gone, each, last):
            return stays
        d = gone
    IFS.rmtree_owned(d)
    return Left(d, d.name, NOT_REMOVED) if _there(d) else None


def _judged_held(
    held: Path, left: Left, gone: Path, each: Callable[[], None], last: Callable[[], str]
) -> Left | None:
    """Move the run ``left``, which is at ``held``, on to ``gone``; unless it is in use after all: then what
    stays.

    A look and a removal after it always leave a moment between them, and the look through a million files
    takes minutes. So the run was first moved out of everybody's reach, in one step, and is judged here:
    what is seen now cannot change any more. One that has changed since the first look goes back to its
    place, and so does one whose lane has come to life meanwhile (``last``). Until that is decided it is
    called `HELD`: whatever ends this pass, the next one judges it like any run, and nothing is lost."""
    try:
        why = _why_stays(held, left, each) or last()
        if not why:
            each()  # these questions may have taken the rest of the time
            fs.DEFAULT.replace_path(held, gone)
            return None
    except OSError:
        why = NOT_REMOVED
    except BaseException:
        _put_back(held, left.path)
        raise
    at = _put_back(held, left.path)
    return Left(at, left.name if at == left.path else at.name, why)


def _why_stays(held: Path, left: Left, each: Callable[[], None]) -> str:
    marks = _marks(held, each)
    if marks is None:
        return UNREADABLE
    if run_in_progress(held, marks):
        return OWNED
    if left.size is None:  # its owner is gone: what it holds need not be asked
        return ""
    try:
        size = look(held, left.quiet_since, CLOCK.wall(), each, held.parent.lstat().st_uid)
        return RECENT if size is None else ""
    except NotOurs as exc:
        return f"{FOREIGN}: {exc}"
    except OSError:
        return UNREADABLE


def _put_back(held: Path, place: Path) -> Path:
    """Where the run is after that: its ``place``, or still ``held`` when that has been taken meanwhile."""
    try:
        if not _there(place):
            fs.DEFAULT.replace_path(held, place)
            return place
    except OSError:
        pass  # it stays under a name that is judged like any run
    return held


def _is_run(d: Path) -> bool:
    return bool(_RUN_DIR.fullmatch(d.name) or _HELD_NAME.fullmatch(d.name))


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
            kept.append({"name": stays.name, "why": stays.why})
        else:
            removed.append(left.name)
    _W.git(repo, "worktree", "prune")
    return removed, kept
