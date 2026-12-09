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

from ...adapters import digest, proc
from ...adapters.clock import DEFAULT as CLOCK
from .. import fsio
from .. import worktree as _W


class TreeBusy(TimeoutError):
    """The tree's removal outlasted the wait: the claim could not run, and may be retried."""


def lock_file(root: Path, tree: Path) -> Path:
    """The reservation file of ``tree``: one per path, in the project's git-ignored local layer."""
    key = digest.hasher(str(Path(tree).resolve()).encode()).hexdigest()[:24]
    return Path(root) / ".ddflow" / "local" / "tree-locks" / f"{key}.lock"


@contextlib.contextmanager
def reserve(root: Path, tree: Path, timeout_s: float) -> Iterator[None]:
    """Hold the reservation of ``tree`` for the block; `fsio.LockTimeout` after ``timeout_s``
    (0 tries once). The wait a claim allows is `[worktree].removal_wait_s`."""
    with fsio.file_lock(lock_file(root, tree), timeout_s):
        yield


def forget_registration(root: Path, tree: Path) -> str:
    """Drop git's registration of THIS missing tree only (never a repository-wide prune, which
    would also drop a peer's transiently missing tree). "" when done or when git holds none;
    else why it could not (an unreadable entry, or a locked one, is never removed)."""
    common = _W.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common.ok:
        return f"git could not locate its directory: {(common.err or common.out).strip()}"
    admin_root = Path(common.out.strip()) / "worktrees"
    want = (Path(tree) / ".git").resolve()
    for admin in sorted(admin_root.glob("*")) if admin_root.is_dir() else ():
        try:
            recorded = (admin / "gitdir").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            continue  # positive evidence: that entry is already gone
        except OSError as exc:  # unreadable: fail closed, never report a registration dropped
            return f"its registration {admin} could not be inspected: {exc}"
        # a relative gitdir (worktree.useRelativePaths) is relative to its admin directory
        if (admin / recorded).resolve() != want:
            continue
        return _drop_unlocked(admin_root.parent, admin)
    return ""


def _drop_unlocked(common: Path, admin: Path) -> str:
    """Remove the registration ``admin`` unless it is locked, with no window for a lock to be lost.

    Checking `locked` and then removing is two steps: a `git worktree lock` between them was
    deleted with the entry (B7039e5dfa1). The entry is first moved OUT of git's `worktrees/`
    (one atomic rename, on one filesystem), where git no longer finds it, so a concurrent lock
    either landed before the move -- and is seen below -- or fails visibly. A locked entry is
    moved back."""
    held = common / f"ddflow-forgetting-{admin.name}-{proc.current_pid()}-{CLOCK.wall_ns()}"
    try:
        fsio.replace_path(admin, held)
    except FileNotFoundError:
        # The entry was there a moment ago and a peer has it now: it may put it back (a locked
        # one), so "gone" cannot be told from "held" without a check-then-act. Refuse; the next
        # call no longer finds the entry in `worktrees/` and then answers for what is true.
        return f"its registration {admin} is being changed by another process; retry"
    except OSError as exc:
        return f"its registration {admin} could not be removed: {exc}"
    if (held / "locked").exists():
        try:
            fsio.replace_path(held, admin)
        except OSError as exc:  # never lose a lock: say where the entry is
            return f"its registration is locked and could not be put back from {held}: {exc}"
        return f"its registration {admin} is locked (`git worktree unlock` first)"
    try:
        fsio.rmtree_owned(held, ignore_errors=False)
    except (OSError, ValueError) as exc:
        try:  # leave it where a retry finds it, not stranded
            fsio.replace_path(held, admin)
        except OSError:  # never lose a registration silently: say where it is
            return f"its registration could not be removed ({exc}) nor put back from {held}"
        return f"its registration {admin} could not be removed: {exc}"
    return ""
