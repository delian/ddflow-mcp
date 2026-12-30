"""A required or merge-blocking gate that FAILED stays failed (DX-skip-failed-gate,
B23bd81462d): a skip over the failure is refused or flagged, and merge refuses a failed ci."""

from __future__ import annotations

from collections.abc import Iterable

from ...config import Config
from ...core import blobref as B
from .. import logblobs as LB


def _failed_run_before_skip(it, gate: str):
    """The failed run a latest skip replaced, or None for any other gate history."""
    if it.gate_outcome(gate) != "skipped":
        return None
    for run in reversed(it.runs_of(gate)):
        if run.outcome != "skipped":
            return run if run.outcome == "failed" else None
    return None


def skipped_after_failure(it, gate: str) -> bool:
    """Is ``gate``'s latest outcome a skip that replaced a FAILED run (DX-skip-failed-gate)?
    Skips between the failure and now do not clear it; any other outcome does."""
    return _failed_run_before_skip(it, gate) is not None


def _valid_failed_tests_more(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _approved_skip_note(approval: str, evidence: dict) -> str:
    """Include only counts the failed run actually recorded, resolving evidence blobs."""
    parts = []
    if "failed_tests" in evidence or "failed_tests_more" in evidence:
        failed_tests = LB.value(evidence, "failed_tests")
        failed_more = LB.value(evidence, "failed_tests_more")
        if (
            isinstance(failed_tests, B.Unavailable)
            or isinstance(failed_more, B.Unavailable)
            or (failed_tests is not None and not isinstance(failed_tests, (list, tuple, dict)))
            or (failed_more is not None and not _valid_failed_tests_more(failed_more))
        ):
            parts.append("failed count unavailable")
        elif failed_tests is not None or failed_more is not None:
            failed = len(failed_tests or ()) + (failed_more or 0)
            parts.append(f"{failed} failed")
    if "baseline" in evidence:
        baseline = LB.value(evidence, "baseline")
        if isinstance(baseline, B.Unavailable):
            parts.append("known-red count unavailable")
        elif isinstance(baseline, dict):
            still_failing = (
                baseline["still_failing"] if "still_failing" in baseline else baseline.get("ids")
            )
            if still_failing is not None:
                if isinstance(still_failing, (list, tuple, dict)):
                    parts.append(f"{len(still_failing)} known red")
                else:
                    parts.append("known-red count unavailable")
    return f"skipped under approval {approval}" + (f" ({', '.join(parts)})" if parts else "")


def _skip_after_failure_note(it, gate: str) -> str:
    """Describe an approved skip with the approval and its failed run's counts."""
    failed_run = _failed_run_before_skip(it, gate)
    if failed_run is None:
        return ""
    approval_value = LB.value(it.gates[gate].evidence or {}, "approval")
    if isinstance(approval_value, B.Unavailable):
        return "skipped under an approval (record unavailable)"
    approval = approval_value.get("ask", "") if isinstance(approval_value, dict) else ""
    if not approval:
        return "skipped after a failed run"
    return _approved_skip_note(approval, failed_run.evidence or {})


#: Outcomes that say a check gave no result: it could not run, or never ran.
_NO_RESULT = ("unavailable", "")


def blocking_checks(
    it, cfg: Config, unsettled: Iterable[str], rerun: Iterable[str] = ()
) -> dict[str, str]:
    """`[gates].merge_blocked_by_failed` gate -> why `ddflow merge` refuses ``it`` over it
    (D-merge-refuses-unrun-checks): it FAILED or was skipped over a failure (B23bd81462d), or,
    under `[merge].unrun_checks = refuse`, it is one of ``unsettled`` (what the item's pipeline
    still owes) and could not run or never ran. ``rerun``: gates the caller just ran itself."""
    out = {}
    for gate in cfg.gates.merge_blocked_by_failed:
        outcome = it.gate_outcome(gate)
        if outcome == "failed":
            out[gate] = "failed"
        elif skipped_after_failure(it, gate):
            out[gate] = "skipped after a failed run"
        elif (
            cfg.merge.unrun_checks == "refuse"
            and outcome in _NO_RESULT
            and gate in unsettled
            and gate not in rerun
        ):
            out[gate] = outcome or "not run"
    return out


def skip_over_failure_refusal(it, gate: str, item: str, required: Iterable[str]) -> str:
    """Why skipping ``gate`` is refused ("" when it is allowed): a REQUIRED gate whose latest
    outcome is failed is not a skip, it is a failure: fix it and re-run."""
    if gate not in required or it.gate_outcome(gate) != "failed":
        return ""
    return (
        f"{gate} is a required gate and its latest outcome is FAILED; that is not skippable. "
        f"Fix it and re-run `ddflow gate run {item} {gate}` so it passes."
    )
