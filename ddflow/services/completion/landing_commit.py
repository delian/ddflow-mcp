"""Which commit of the target landed a branch, for a merge recorded after the fact
(B-rerun-merge-records-main-tip-as-landing).

A re-run took the target's tip, which is whatever was committed last: an event commit made after
the landing was recorded and reported as the merge.

Ports and adapters: git only, through `infra.worktree`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ...core import globs as G
from ...core.bookkeeping import is_state
from ...infra import worktree as W


def _holds(repo: Path, commit: str, head: str) -> bool:
    return W.git(repo, "merge-base", "--is-ancestor", head, commit).ok


def _worked_since(repo: Path, since: str, head: str, paths: Sequence[str]) -> bool:
    """Did a commit between ``since`` and ``head``, merges apart, write the item's files (with
    no declared globs: anything but ddflow's own files)? True when git cannot tell."""
    seen = W.git(repo, "log", "--no-merges", "--name-only", "--pretty=format:", f"{since}..{head}")
    if not seen.ok:
        return True
    changed = [f for f in seen.out.splitlines() if f and not is_state(f)]
    return any(not paths or any(G.match(f, g) for g in paths) for f in changed)


def landing_commit(repo: Path, base: str, head: str, earlier: str, paths: Sequence[str]) -> str:
    """The commit of ``base`` that landed ``head``.

    ``earlier`` is the landing the item was re-claimed after: when the branch holds no work of
    its own since, that is still the landing (it may only have been synced onto the target).
    Else the oldest commit of the target's own line that holds ``head``, or ``head`` itself when
    the target was fast-forwarded to it. The target's tip when none holds it (a squash)."""
    tip = W.rev(repo, base) or ""
    if earlier and _holds(repo, head, earlier) and not _worked_since(repo, earlier, head, paths):
        return W.rev(repo, earlier) or earlier
    newer = W.git(repo, "rev-list", "--first-parent", base, f"^{head}")
    if not head or not newer.ok:
        return tip
    line = newer.out.split()  # newest first: those that hold `head` come before those that do not
    low, high = 0, len(line)
    while low < high:
        middle = (low + high) // 2
        if _holds(repo, line[middle], head):
            low = middle + 1
        else:
            high = middle
    if not low:
        return head if not line else tip
    oldest = line[low - 1]
    return head if W.rev(repo, f"{oldest}^1") == head else oldest
