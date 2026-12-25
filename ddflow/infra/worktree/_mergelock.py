"""One merge at a time per checkout.

`git merge` writes the index, the files, ``MERGE_HEAD`` and ``MERGE_MSG`` in steps, and runs
the project's hooks between them. A second merge, or an event-log commit, in the same checkout
during those steps deletes the first one's merge state (B5fba98f087) or commits it as merged
without its files (Bf355bd43db). Every ddflow command that merges into a checkout or commits in
it holds this lock around those steps. The kernel releases it when its holder dies; the empty
file stays.

Order: this lock first, then the event-commit lock, then git's own ``index.lock``.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from .. import fsio as RFS
from .. import git as G
from .. import worktree as _W
from ._mergecore import GIT_REFUSED
from ._mergeroll_git import OWN_LOCK

#: In the checkout's git directory. Not the swarm pilot's `ddflow-target-merge.lock`
#: (`services.merge`): that one is held around a whole `ddflow merge` command, which takes this.
LOCK_NAME = "ddflow-merge.lock"

#: Seconds of waiting after which the waiter is told what it waits for.
NOTICE_S = 1.0

_held = threading.local()


class LockUnknown(RFS.LockTimeout):
    """The lock could not be located or opened: going on without it is no answer."""

    def __init__(self, checkout: Path, why: str) -> None:
        TimeoutError.__init__(self, f"the merge lock of {checkout} could not be taken: {why}")


def busy(checkout: Path, wait_s: float, why: RFS.LockTimeout | None = None) -> G.GitResult:
    """The refusal of a merge that could not get the lock."""
    if isinstance(why, LockUnknown):
        return G.GitResult(
            GIT_REFUSED,
            "",
            f"{why}; nothing was merged. Run the merge again.",
            attempted=False,
        )
    return G.GitResult(
        GIT_REFUSED,
        "",
        f"another ddflow merge or event-log commit held {checkout} for over {wait_s:g}s "
        "([worktree].merge_wait_s); nothing was merged. Run the merge again.",
        attempted=False,
    )


def _clear_own_git_locks(git_dir: Path) -> None:
    """Remove the git locks a killed put-back left. ddflow takes them only while it holds the merge
    lock, and that is ours now: whoever wrote `OWN_LOCK` is gone. Any other lock is git's."""
    for name in ("index.lock", "MERGE_HEAD.lock"):
        lock = git_dir / name
        with contextlib.suppress(OSError):
            if RFS.read_regular_file_nofollow(lock) == OWN_LOCK:
                lock.unlink()


@contextlib.contextmanager
def merge_lock(
    checkout: Path, wait_s: float, *, on_wait: Callable[[float], None] | None = None
) -> Iterator[None]:
    """Hold ``checkout``'s merge lock, waiting at most ``wait_s``; `LockTimeout` past that.

    A thread that holds it already goes straight on (a landing holds it around its shard
    commit and its merge, which each take it too). A directory git says is no repository has no
    merge to protect, so nothing is held; one git cannot answer for raises `LockUnknown`."""
    located = _W.git(checkout, "rev-parse", "--absolute-git-dir")
    if not located.ok and "not a git repository" in located.err:
        yield
        return
    if not located.ok or not located.out:
        raise LockUnknown(
            checkout, "git could not say where it is: " + (located.err or f"exit {located.code}")
        )
    lock = str(Path(located.out) / LOCK_NAME)
    mine = _held.__dict__.setdefault("locks", set())
    if lock in mine:
        yield
        return
    turn = contextlib.ExitStack()
    try:
        turn.enter_context(RFS.file_lock(lock, wait_s, on_wait=on_wait, notice_s=NOTICE_S))
    except RFS.LockTimeout:
        raise
    except OSError as exc:  # a git directory that cannot be written, a full disk
        raise LockUnknown(checkout, str(exc)) from exc
    with turn:
        _clear_own_git_locks(Path(located.out))
        mine.add(lock)
        try:
            yield
        finally:
            mine.discard(lock)
