"""A per-tree reservation: what lets a slow removal run WITHOUT the event log's append lock.

`dispose_tree` used to hold the log's global append lock through ``git worktree remove`` so a
claim could not land on the tree being deleted (B19d87ac436); on a big tree that stalled every
unrelated writer for minutes (B-worktree-disposal-global-event-lock). The exclusion now lives
here, scoped to one tree: the disposer takes the tree's reservation while it still holds the
log lock for its lease check, lets the log go, and removes. A claim appends its lease and then
`create`s the tree, which takes the same reservation, so it waits for the removal to end and
then finds no tree and makes a new one -- exactly what the global lock gave, for one path only.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

from ...adapters import digest
from .. import fsio

#: How long a claim waits for a removal of its own tree before it stops with a message; also
#: how long a disposer waits for a peer disposing of the same tree (it never waits: see
#: `dispose_tree`). Bounded on purpose (r-bounded-everything).
WAIT_S = 600.0


def lock_file(root: Path, tree: Path) -> Path:
    """The reservation file of ``tree``: one per path, in the project's git-ignored local layer."""
    key = digest.hasher(str(Path(tree).resolve()).encode()).hexdigest()[:24]
    return Path(root) / ".ddflow" / "local" / "tree-locks" / f"{key}.lock"


@contextlib.contextmanager
def reserve(root: Path, tree: Path, timeout_s: float = WAIT_S) -> Iterator[None]:
    """Hold the reservation of ``tree`` for the block; `fsio.LockTimeout` after ``timeout_s``
    (0 tries once)."""
    with fsio.file_lock(lock_file(root, tree), timeout_s):
        yield
