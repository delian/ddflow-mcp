"""Explicit completion SHA validation and recorded landing matching."""

from __future__ import annotations

from pathlib import Path

from ....core import outcome as O
from ....infra import worktree as W
from ....services import verify_shas as VS


def _invalid_sha_outcome(item: str, error: str, check: bool) -> O.Outcome:
    """Return the preview or refusal for an invalid explicit completion SHA (B6a15a8dd00)."""
    if check:
        return O.failed(
            "item.checked",
            error,
            id=item,
            check_only=True,
            may_complete=False,
            blockers=[error],
            hard=[],
            unmet_gates=[],
            coverage_gaps=[],
            coverage_note="",
            warnings=[],
            independence="",
        )
    return O.refused(
        "item.completed",
        f"{error}; no completion was recorded. A wrong completion SHA already on "
        f"record can be corrected with `ddflow correct {item} --field sha --text SHA "
        "--reason WHY`.",
        id=item,
    )


def _same_recorded_landing(repo: Path, it, candidate: str, resolved: str) -> bool:
    """Whether resolved is the exact landing or its on-base patch-equivalent twin."""
    known = W.rev(repo, candidate)
    if resolved in (candidate, known):
        return True
    base = getattr(it, "base", "") or W.default_branch(repo)
    if not known or not VS._is_ancestor(repo, resolved, base):
        return False
    wanted = VS._patch_id(repo, candidate)
    return bool(wanted and wanted == VS._patch_id(repo, resolved))


def _validated_completion_sha(repo: Path, it, sha: str) -> tuple[str, str, str]:
    """Return (resolved, refusal, warning) for an explicit completion SHA."""
    if not sha:
        return "", "", ""
    resolved = W.rev(repo, sha)
    if not resolved:
        return "", f"{sha!r} names no commit in this repository", ""
    recorded = {candidate for candidate in (it.merged_sha, it.landed_after) if candidate}
    matching = {
        candidate for candidate in recorded if _same_recorded_landing(repo, it, candidate, resolved)
    }
    if recorded and not matching:
        expected = ", ".join(sorted(candidate[:12] for candidate in recorded))
        warning = (
            f"{sha!r} resolved to {resolved[:12]}, which does not match this item's "
            f"recorded landing {expected}. If that was the wrong completion argument, correct "
            f"the new record with `ddflow correct {it.id} --field sha --text SHA --reason WHY`."
        )
        return resolved, "", warning
    return resolved, "", ""
