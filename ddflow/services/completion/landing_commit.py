"""Which commit of the target landed a branch, for a merge recorded after the fact
(B-rerun-merge-records-main-tip-as-landing).

A re-run took the target's tip, which is whatever was committed last: an event commit made after
the landing was recorded and reported as the merge.

Ports and adapters: git only, through `infra.worktree`."""

from __future__ import annotations

from pathlib import Path

from ...core.bookkeeping import is_state
from ...infra import worktree as W


def _holds(repo: Path, commit: str, head: str) -> bool:
    return W.git(repo, "merge-base", "--is-ancestor", head, commit).ok


#: How a branch's reflog names a commit made ON it. A merge, a reset or a fast-forward moves the
#: branch onto work made elsewhere, which commit ancestry cannot tell from its own.
_MADE_HERE = ("commit:", "commit (amend):", "cherry-pick:", "revert:")


def _replayed(repo: Path, commit: str, head: str) -> bool:
    """Is the change of ``commit`` in ``head`` under another id (a rebase, a pick)?"""
    seen = W.git(repo, "cherry", head, commit, f"{commit}^")
    return seen.ok and seen.out.startswith("-")


def _worked_since(repo: Path, branch: str, since: str, head: str) -> bool:
    """Was a commit of the branch's own made after ``since`` and landed in ``head``? ddflow's own
    files apart. A branch with no reflog left says nothing: the landing already known stands."""
    log = W.git(repo, "reflog", "show", "--format=%H %gs", branch, "--")
    if not log.ok:
        return False
    for line in log.out.splitlines():
        sha, _, said = line.partition(" ")
        if not said.startswith(_MADE_HERE) or _holds(repo, since, sha):
            continue
        if not (_holds(repo, head, sha) or _replayed(repo, sha, head)):
            continue  # made, then taken back or dropped
        files = W.git(repo, "show", "--name-only", "--pretty=format:", sha)
        if not files.ok or any(f and not is_state(f) for f in files.out.splitlines()):
            return True
    return False


def landing_commit(repo: Path, base: str, branch: str, head: str, earlier: str) -> str:
    """The commit of ``base`` that landed ``head``, the tip of ``branch``.

    ``earlier`` is the landing the item was re-claimed after: when no commit of the branch's
    own has landed since, that is still the landing (it may only have been synced onto the target).
    Else the oldest commit of the target's own line that holds ``head``, or ``head`` itself when
    the target was fast-forwarded to it. The target's tip when none holds it (a squash)."""
    tip = W.rev(repo, base) or ""
    if earlier and _holds(repo, head, earlier) and not _worked_since(repo, branch, earlier, head):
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
