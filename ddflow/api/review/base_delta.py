"""A delta of an item that changed nothing itself since its review, while the base branch changed a file
the item changes too (B8ca129cd14): that alone makes the review stale for `ddflow merge`
(`services.completion.review_fresh`), so the delta shows exactly that. It is no round of
`[review].max_rounds` (`BASE_ROUND` in the evidence): the author did not cause it, and the head it
covers is recorded, so only another change of the base makes another.

Ports and adapters: git through `infra.worktree`; which files moved is asked of triage's own
comparison and of the merge's rule (`review_fresh.exempt_globs`), so the three agree."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...infra import worktree as W
from ...services import logblobs as LB
from ...services.completion import review_fresh as RF
from ...services.gates import reviewed_paths as RP
from ...services.gates.rounds import BASE_ROUND, delta_rounds
from ..gates import item_tree
from .delta import _DELTA_HOW, _base_diff
from .records import _last_review
from .triaging import _filtered_moved

#: Behind "nothing changed" when it is only known of the item's own work.
_UNKNOWN = (
    " Whether the base branch changed a file of the item cannot be told here (no worktree, or a "
    "review that recorded no files): when `merge` calls the review stale, `--full` is the way."
)


def _files(repo: Path, cfg, st, it, a: dict[str, Any]) -> list[str] | None:
    """The files the last review saw, or the item changes, that hold other content now and count
    against the review; None when that cannot be told (no tree, a record that names no files)."""
    last = _last_review(it, a["gate"])
    wt, _held = item_tree(repo, cfg, st, it, a["called_from"])
    moved = _filtered_moved(repo, it, wt, last, cfg) if last and wt is not None else None
    if not moved or wt is None:
        return moved
    base = it.base or cfg.worktree.base_ref or W.default_branch(repo)
    exempt = RF.exempt_globs(wt, cfg, last, "HEAD", base)
    gone = {p for p in moved if not (wt / p).exists()}
    seen = LB.value(last, RP.REVIEWED_PATHS_FIELD)
    return [p for p in moved if not RP.ignorable(p, seen, (), exempt, gone)]


def pick(repo: Path, cfg, st, it, a: dict[str, Any]) -> tuple[str, str, str] | None:
    """(diff, how, why not) of what the base changed in the item's files since its last review, for a delta
    that found no change of the item's own; None when there is none. Marks the call uncounted."""
    if it is None or a["chunks"]:
        return None
    files = _files(repo, cfg, st, it, a)
    if files is None and not it.merged_sha:
        a["base_unknown"] = _UNKNOWN
    if not files:
        return None
    head = str(_last_review(it, a["gate"]).get("reviewed_head") or "")
    try:
        diff = _base_diff(repo, it, head, a.get("source"), files)
    except RuntimeError as exc:
        return "", "", f"the delta could not be produced ({exc}); `--full` reviews the whole diff."
    if not diff.strip():
        return None
    a["of_the_base"] = True
    a["uncounted"] = {BASE_ROUND: files, "delta_rounds": delta_rounds(it, a["gate"])}
    n = f"{len(files)} file{'' if len(files) == 1 else 's'}"
    what = f"what the base branch changed in {n} of this item since {head[:10]}"
    return diff, f"{_DELTA_HOW}{what}", ""
