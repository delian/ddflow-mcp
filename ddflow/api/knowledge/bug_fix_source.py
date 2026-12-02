"""Select the committed source of a bug repair for regression verification."""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ...core.records.items import Item
from ...core.records.state import State
from ...infra import worktree as W
from ...services import completion as CM
from .regression import _owns_unlanded_fix


def _has_landing_pair(item: Item | None) -> bool:
    """Whether ``item`` landed through ddflow's own merge: it records both the target
    before the landing and the landing itself, the pair a pre-fix check runs between."""
    return bool(item is not None and item.landed_before and item.landed_after)


def _fixing_item(st: State, cfg: Config, bug_id: str) -> Item | None:
    """The item whose source is the fix: the bug's fix task while it works somewhere --
    in its worktree, or landed with a before/after pair; else -- for `bug found
    --item X --no-task`, or a fix made in the item that found the bug while its own
    fix task stayed unclaimed (B-bug-fixed-other-item-unverified) -- X while it works
    in a worktree, or X landed through ddflow's own merge (a landed_before/landed_after
    pair) named as the pre-fix source (Bb49d834e90). Only then: a landed X recorded
    through a pull request, which keeps only `merged_sha` and no before/after pair,
    may have been merely where an older bug was seen."""
    rec = st.bugs.get(bug_id)
    if rec is None:
        return None
    fix_task = CM.fix_task_for(st, bug_id, cfg)
    # The bug's own fix task names the source only while it actually works somewhere, or
    # has already landed (by any path -- a PR keeps only `merged_sha`, no before/after
    # pair, yet still landed: mirroring the found-item guard just below, so it does not
    # fall through to a stale found item). An unclaimed one is not the source, and the
    # item the bug was found on (working in its own worktree, or landed) is looked up next.
    if fix_task is not None and (
        fix_task.worktree
        or _has_landing_pair(fix_task)
        or fix_task.landed_after
        or fix_task.merged_sha
    ):
        return fix_task
    found_on = st.items.get(rec.item) if rec.item else None
    if _has_landing_pair(found_on):
        return found_on
    if (
        found_on is not None
        and found_on.worktree
        and not (found_on.landed_after or found_on.merged_sha)
    ):
        return found_on
    # No working source: the unclaimed fix task (so `_verify_regression` records the
    # could-not-run gap with its remedy -- claiming the fix task is the fix), or nothing
    # (the close is refused demanding one, Bb49d834e90).
    return fix_task


def _branch_fix_sources(
    repo: Path, cfg: Config, st: State, item: str, ref: str
) -> tuple[Path | None, tuple[str, str, str] | tuple[()], str]:
    """Resolve the repair and compare only immutable commits on the reporting branch."""
    bug = st.bugs[item]
    fixing = _fixing_item(st, cfg, item)
    if _owns_unlanded_fix(fixing, bug):
        return None, (), "the bug's own fix task must land before the bug can close"
    if (
        fixing is None
        or fixing.id != bug.item
        or not fixing.worktree
        or fixing.merged_sha
        or fixing.landed_after
    ):
        return None, (), "the reporting item must have an unmerged worktree"
    tree = W.load_path(repo, fixing.worktree)
    tip = W.rev(tree, "HEAD") if tree.is_dir() else ""
    if not tip or (fixing.branch and W.rev(repo, fixing.branch) != tip):
        return None, (), "the reporting item's branch is not checked out in its worktree"
    fix = W.rev(tree, ref)
    if not fix or not W.git(repo, "merge-base", "--is-ancestor", fix, tip).ok:
        return None, (), "the repair commit is not on the reporting item's branch"
    base = W.rev(
        repo, fixing.base_sha or fixing.base or cfg.worktree.base_ref or W.default_branch(repo)
    )
    if not base or W.git(repo, "merge-base", "--is-ancestor", fix, base).ok:
        return None, (), "the repair commit must be after the reporting item forked from its base"
    before = W.rev(repo, f"{fix}^1")
    if not before:
        return None, (), "the repair commit has no parent to verify"
    return tree, (fix, before, tip), ""
