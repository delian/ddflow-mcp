"""Emptying the shared package caches (`<root>/cache`) without taking them from a run.

Every lane's children use the same caches: a ci run's pre-commit environments and uv's wheels are in them.
A trim that emptied them under another lane's ci made that run fail after its whole suite
(B-cache-trim-removes-running-ci-hook-envs). So they are emptied only while no ci run and no test run is
alive in any lane's folder, by the markers those runs leave there. What the caches hold is moved aside
first, which is instant, and removed after, which can take long: a run that starts meanwhile makes its own.
The look and the move happen under one lock (`door`), and a ci run leaves its marker under it: it is seen,
or it begins after the move.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path

from ..adapters import fs, fsio
from ..adapters import proc as P
from ..adapters.entropy import DEFAULT as ENTROPY

#: The owner file beside a scratch tree (`ci.scratch.OWNER_SUFFIX`): ``pid start-ticks``.
_OWNERS = "*.owner"
#: What was moved aside, inside the caches so that it counts in their size until it is gone: first under a
#: name it may still come back from, then, with no run found, under the one name anybody removes.
_ASIDE, _GONE = ".aside-", ".gone-"


#: Beside the caches: held to look for runs and move the caches, and to leave the marker of a ci run.
_DOOR = "cache.lock"


@contextlib.contextmanager
def door(root: Path, wait_s: float) -> Iterator[bool]:
    """Hold the caches' lock; False when it cannot be had within ``wait_s``. The holder only looks and
    renames, so a run waits for it but is never held up by a removal."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(fsio.file_lock(root / _DOOR, wait_s))
        except (OSError, fsio.LockTimeout):
            yield False
        else:
            yield True


def _owned(marker: Path) -> bool:
    """Does the process ``marker`` names still run? One that cannot be read or judged counts as running."""
    try:
        said = marker.read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    if not said or not said[0].isdigit():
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
            if lane.name == "cache":
                continue
            for marker in lane.glob(_OWNERS):
                if _owned(marker):
                    return f"{lane.name}/{marker.stem}"
            if live := runs(lane):
                return f"{lane.name}/{live[0]}"
    return ""


def move_aside(cache: Path) -> None:
    """Move what ``cache`` holds aside, each entry in one step."""
    aside = cache / f"{_ASIDE}{ENTROPY.uuid4()}"
    with contextlib.suppress(FileNotFoundError):  # no cache, or an entry another trim took first
        for child in sorted(cache.iterdir()):
            if child.name.startswith((_ASIDE, _GONE)):
                continue
            aside.mkdir(exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                fs.DEFAULT.replace_path(child, aside / child.name)


def put_back(cache: Path) -> None:
    """Under the `door`: undo every `move_aside`, one that was cut short too; an entry a run has made anew
    meanwhile stays. An entry that will not move is left for the next trim."""
    for aside in sorted(cache.glob(f"{_ASIDE}*")):
        with contextlib.suppress(OSError):
            for child in sorted(aside.iterdir()):
                if not (cache / child.name).exists():
                    fs.DEFAULT.replace_path(child, cache / child.name)
    sweep(cache)


def give_up(cache: Path) -> None:
    """Under the `door`: what was moved aside, now or by a trim that was cut short, is not coming back."""
    for aside in sorted(cache.glob(f"{_ASIDE}*")):
        fs.DEFAULT.replace_path(aside, cache / f"{_GONE}{aside.name.removeprefix(_ASIDE)}")


def given_up(cache: Path) -> list[Path]:
    """What is to be removed, by this trim or by one that was cut short. No run and no other trim holds
    any of it, so this needs no lock."""
    found: list[Path] = []
    for aside in sorted(cache.glob(f"{_GONE}*")):
        with contextlib.suppress(OSError):
            found += sorted(aside.iterdir())
    return found


def sweep(cache: Path) -> None:
    """Remove the folders things were moved to, once empty."""
    for aside in [*cache.glob(f"{_ASIDE}*"), *cache.glob(f"{_GONE}*")]:
        with contextlib.suppress(OSError):
            aside.rmdir()
