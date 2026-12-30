"""Emptying the shared package caches (`<root>/cache`) without taking them from a run.

Every lane's children use the same caches: a ci run's pre-commit environments and uv's wheels are in them.
A trim that emptied them under another lane's ci made that run fail after its whole suite
(B-cache-trim-removes-running-ci-hook-envs). So they are emptied only while no ci run and no test run is
alive in any lane's folder, by the markers those runs leave there. They are renamed as a whole, in one step,
and removed after, which can take long: a run that starts meanwhile makes its own. The look and the rename
happen under one lock (`door`), and a ci run leaves its marker under it: it is seen, or it begins after. A
ci run that did not get the lock in time goes on without it, so a look that took that long renames nothing.

What this does not promise: a test run writes its marker from the project's own conftest, which knows no
lock. One that starts in the instant between the look at its lane and the rename has to make its caches
anew. It has only just started; the loss this module is about is that of a run at any point of its work.
"""

from __future__ import annotations

import contextlib
import errno
from collections.abc import Callable
from pathlib import Path

from ..adapters import fs, fsio
from ..adapters import proc as P
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.entropy import DEFAULT as ENTROPY
from ..adapters.unreviewed import UnreviewedWrite
from ..infra import fsio as IFS

#: The owner file beside a scratch tree (`ci.scratch.OWNER_SUFFIX`): ``pid start-ticks``.
_OWNERS = "*.owner"
#: errno of a directory another writer refilled (or replaced) while it was being removed.
_REFILLED = (errno.ENOTEMPTY, errno.EEXIST, errno.EISDIR, errno.ENOTDIR, errno.EBUSY)
#: What the caches are renamed to, beside them, until they are removed.
_GONE = "cache.gone-"
#: Beside the caches: held to look for runs and move the caches, and to leave the marker of a ci run.
_DOOR = "cache.lock"
#: Beside the caches: when a look for runs could not tell, and what it said.
_LOOKED = "cache.looked"


def door(root: Path, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """The caches' lock. Its holder only looks and renames: nobody waits here for a removal."""
    return fsio.file_lock(root / _DOOR, wait_s)


def _owned(marker: Path) -> bool:
    """Does the process ``marker`` names still run? One that cannot be read or judged counts as running."""
    try:
        said = marker.read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    if not said or not said[0].isdecimal():
        return True
    pid = int(said[0])
    if not P.alive(pid):
        return False
    now = P.proc_start(pid)
    return len(said) == 1 or not now or now == said[1]


def user_of(root: Path, runs: Callable[[Path], list[str]]) -> str:
    """The ci run or test run alive under ``root``, in any lane's folder, "" for none. ``runs`` names the
    test runs of one lane that are alive or cannot be judged."""
    with contextlib.suppress(FileNotFoundError):
        for lane in sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()):
            if lane.name == "cache" or lane.name.startswith(_GONE):
                continue
            for marker in lane.glob(_OWNERS):
                if _owned(marker):
                    return f"{lane.name}/{marker.stem}"
            if live := runs(lane):
                return f"{lane.name}/{live[0]}"
    return ""


class TooMuch(Exception):
    """A look came to its limit."""


def newest_user(
    runs: list[Path], used: Callable[[Path, Callable[[], None]], bool], limit_s: float, entries: int
) -> str:
    """The first of ``runs`` that ``used`` says is in use, newest first: one in progress is found
    without the old ones; "" for none. ``used`` calls what it is given at each file it looks at, and
    that raises `TooMuch` after ``limit_s`` seconds or ``entries`` files."""
    end, left = CLOCK.monotonic() + limit_s, entries

    def each() -> None:
        nonlocal left
        left -= 1
        if left < 0 or CLOCK.monotonic() > end:
            raise TooMuch

    def made(run: Path) -> float:
        try:
            return run.lstat().st_mtime
        except OSError:  # gone, or not to be read: ``used`` judges it
            return 0.0

    for run in sorted(runs, key=made, reverse=True):
        if used(run, each):
            return f"{run.parents[1].name}/{run.name}"
    return ""


def could_not_tell(root: Path, said: str, runs: int, limit_s: float, now: float) -> str:
    """Why the caches are kept after a look at ``runs`` test runs that came to its limit. The answer is
    kept: the next look would cost as much, and every lane's start begins with one."""
    why = (
        f"{said}: ddflow could not tell in {limit_s:.0f} s whether one of {runs} test runs without a "
        f"marker still uses it. They are in the lanes' folders in {root}; `ddflow work tmp --clean` "
        "removes a lane's own"
    )
    with contextlib.suppress(OSError, UnreviewedWrite):  # then the next command looks again
        fsio.atomic_write(root / _LOOKED, f"{now}\n{why}")
    return why


def remembered(root: Path, now: float, for_s: float) -> str:
    """What a look less than ``for_s`` ago could not tell; "" for none, or a note nobody can read."""
    try:
        at, _, why = (root / _LOOKED).read_text(encoding="utf-8").partition("\n")
        return why if 0 <= now - float(at) < for_s else ""
    except (OSError, ValueError):
        return ""


def set_aside(cache: Path) -> None:
    """Under the `door`: take the caches out of use, in one step."""
    with contextlib.suppress(FileNotFoundError):  # nothing to take
        fs.DEFAULT.replace_path(cache, cache.with_name(f"{_GONE}{ENTROPY.uuid4()}"))
        cache.mkdir(exist_ok=True)  # a writer may have made it already


def out_of_use(cache: Path) -> list[Path]:
    """The caches taken out of use and not removed yet, by this trim or by one that was cut short."""
    return [p for p in sorted(cache.parent.glob(f"{_GONE}*")) if p.is_dir() and not p.is_symlink()]


def _children(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:  # another trim removed it
        return []


def remove(cache: Path, warnings: list[str] | None) -> OSError | None:
    """Remove what is out of use. Every entry is tried, so one bad entry never spares the rest; the first
    failure that is no race with another trim is returned, a race is said in ``warnings``."""
    hard: OSError | None = None
    for old in out_of_use(cache):
        for child in _children(old):
            try:
                if child.is_dir() and not child.is_symlink():
                    IFS.rmtree_owned(child)
                else:
                    child.unlink(missing_ok=True)
            except FileNotFoundError:
                continue  # another trim removed it first: the aim is reached
            except OSError as exc:
                if exc.errno not in _REFILLED:  # permissions, read-only
                    hard = hard or exc
                elif warnings is not None:
                    why = f"could not be fully emptied ({exc.strerror})"
                    warnings.append(f"the temporary cache {why}")
        with contextlib.suppress(OSError):  # not empty: its rest goes with the next trim
            old.rmdir()
    return hard
