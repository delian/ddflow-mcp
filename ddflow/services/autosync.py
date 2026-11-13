"""Auto-sync (GM-auto-sync-main): a lane behind its base is brought up to date once, before its
gates, so the ci / unit_tests baseline is compared against the right base (B1c1e1c9213).

Policy only; the git work is `branchsync.sync`. The `[worktree]` knobs `auto_sync`,
`auto_sync_when`, `auto_sync_strategy` and `auto_sync_refuse_on_conflict` steer it. A conflict is
reported and never resolved; the primary checkout is never touched; history is rewritten only
when the user chose the "rebase" strategy.
"""

from __future__ import annotations

from pathlib import Path

from ..infra import worktree as W

#: the gates whose baseline comparison is only right against an up-to-date branch.
GATES = ("ci", "unit_tests")


def wanted(cfg, when: str) -> bool:
    """Is auto-sync on for this moment (``when`` is "claim" or "gate")?"""
    w = cfg.worktree
    return bool(w.auto_sync) and w.auto_sync_when in (when, "both")


def is_primary(repo: Path, tree: Path) -> bool:
    """The primary checkout is never synced: an agent there has no branch of its own."""
    try:
        return tree.resolve() == repo.resolve()
    except OSError:
        return True


def usable(repo: Path, tree: Path | None) -> bool:
    """``tree`` is a checkout of its own: its git top level is ``tree`` itself, and not the
    primary checkout (a path merely inside the primary is that checkout for git)."""
    if tree is None or is_primary(repo, tree):
        return False
    top = W.git(tree, "rev-parse", "--show-toplevel")
    if not top.ok or not top.out:
        return False
    try:
        return (
            Path(top.out).resolve() == tree.resolve() and Path(top.out).resolve() != repo.resolve()
        )
    except OSError:
        return False


def blocks(cfg, status: str, aborted: bool = True) -> bool:
    """Does this sync outcome stop the gate? A conflict, when asked to; always when the abort
    that should have restored the branch failed (the tree may be mid-merge)."""
    if not aborted:
        return True
    return status == "conflict" and bool(cfg.worktree.auto_sync_refuse_on_conflict)


def fork_point(repo: Path, tree: Path, base: str) -> str:
    """The commit of ``base`` the checkout ``tree`` contains, when ``base`` has moved past it:
    where a gate's baseline is measured (B1c1e1c9213), so main's later breakage is not the
    branch's baseline. That is the merge-base of ``tree`` and ``base``, also for a lane that has
    no commit of its own yet. "" (measure ``base``'s tip) when the tree is up to date with
    ``base``, when git cannot say, or when the tree is a detached checkout holding only commits
    ``base`` already has (a finished item's merged commit, a scratch tree: there is no lane)."""
    tip, head = W.rev(repo, base), W.rev(tree, "HEAD")
    if not tip or not head or tip == head:
        return ""
    mb = W.git(tree, "merge-base", tip, head)
    if not mb.ok or not mb.out or mb.out == tip:
        return ""
    if mb.out == head and not (usable(repo, tree) and W.git(tree, "symbolic-ref", "-q", "HEAD").ok):
        return ""
    return mb.out
