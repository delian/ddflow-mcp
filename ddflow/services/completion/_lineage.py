"""Is a recorded run on the tree a merge reconciled (Bc4493be9c1)?

`merge` records the reconcile at the merge commit M and then commits `events: merge <item>` on
top, so a `gate run` made after the merge records that LATER commit. A leaf of its own (like
`_changed`) so `rules` stays under its size guard and the gates package keeps its public surface.
"""

from __future__ import annotations

from pathlib import Path

from ...core.bookkeeping import is_state
from ...infra import worktree as W


def descends_by_state_only(ancestor: str, head: str, cwd: Path) -> bool:
    """Is commit ``head`` a descendant of ``ancestor`` that added nothing but `.ddflow/` state
    (event shards, blobs) since? A commit that is not a descendant, an unknown commit, git
    failing, or any source path changed is False. ``head`` itself being ``ancestor`` is not
    asked here: the caller's prefix test answers that without git."""
    if not ancestor or not head:
        return False
    behind = W.git(cwd, "merge-base", "--is-ancestor", ancestor, head)
    if behind.unavailable or behind.code != 0:  # 1 is "no"; anything else could not say
        return False
    changed = W.git(cwd, "diff", "--name-only", "-z", ancestor, head)
    return changed.ok and not any(f for f in changed.out.split("\0") if f and not is_state(f))
