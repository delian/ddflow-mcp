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

#: In the checkout's git directory. Not the swarm pilot's `ddflow-target-merge.lock`
#: (`services.merge`): that one is held around a whole `ddflow merge` command, which takes this.
LOCK_NAME = "ddflow-merge.lock"

#: Seconds of waiting after which the waiter is told what it waits for.
NOTICE_S = 1.0

_held = threading.local()


def busy(checkout: Path, wait_s: float) -> G.GitResult:
    """The refusal of a merge that could not get the lock in time."""
    return G.GitResult(
        GIT_REFUSED,
        "",
        f"another ddflow merge or event-log commit held {checkout} for over {wait_s:g}s "
        "([worktree].merge_wait_s); nothing was merged. Run the merge again.",
        attempted=False,
    )


@contextlib.contextmanager
def merge_lock(
    checkout: Path, wait_s: float, *, on_wait: Callable[[float], None] | None = None
) -> Iterator[None]:
    """Hold ``checkout``'s merge lock, waiting at most ``wait_s``; `LockTimeout` past that.

    A thread that holds it already goes straight on (a landing holds it around its shard
    commit and its merge, which each take it too). A directory git does not know has no merge
    to protect, so nothing is held."""
    located = _W.git(checkout, "rev-parse", "--absolute-git-dir")
    if not located.ok or not located.out:
        yield
        return
    lock = str(Path(located.out) / LOCK_NAME)
    mine = _held.__dict__.setdefault("locks", set())
    if lock in mine:
        yield
        return
    with RFS.file_lock(lock, wait_s, on_wait=on_wait, notice_s=NOTICE_S):
        mine.add(lock)
        try:
            yield
        finally:
            mine.discard(lock)
