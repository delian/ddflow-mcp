"""Is an existing task branch a sane thing to build a worktree on? (GR-claim-base)

A new branch forks at the base's current tip, so it is fresh by construction. An EXISTING
branch can share no history with the base (after a history rewrite) or sit far behind it;
the claim says which, and what to do, instead of rebuilding a tree the agent must then
repair by hand.
"""

from __future__ import annotations

from pathlib import Path

from .. import worktree as _W
from . import _state


def _count(root: Path, spec: str) -> int | None:
    n = _state._count(root, spec)  # the one commit counter; -1 is its "could not tell"
    return None if n < 0 else n


def unrelated(root: Path, branch: str, base: str) -> str:
    """The refusal text when ``branch`` and ``base`` share no commit, else ''."""
    # Exit 1 is git's "no common ancestor"; any other failure (a bad ref, a missing object)
    # says nothing about the history, so it is not a reason to rename the branch.
    if _W.git(root, "merge-base", branch, base).code != 1:
        return ""
    return (
        f"branch {branch} has no history in common with {base} (a history rewrite, or a branch "
        f"made elsewhere), so a worktree on it cannot be merged into {base}. Keep it aside with "
        f"`git branch -m {branch} {branch}-old`, claim again to fork a fresh branch from {base}, "
        f"and bring its commits over with `git cherry-pick` of the ones you want."
    )


def behind_note(root: Path, branch: str, base: str) -> str:
    """How far an existing branch with work of its own is behind ``base``, else ''."""
    behind = _count(root, f"{branch}..{base}")
    ahead = _count(root, f"{base}..{branch}")
    if behind is None or ahead is None:
        return f"{branch} against {base}: git could not count the commits behind and ahead"
    if not behind or not ahead:
        return ""
    return f"{branch} was {behind} commit(s) behind {base} and carries {ahead} of its own"
