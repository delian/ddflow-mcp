"""A required or merge-blocking gate that FAILED stays failed (DX-skip-failed-gate,
B23bd81462d): a skip over the failure is refused or flagged, and merge refuses a failed ci."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from ...config import Config
from ...core import blobref as B
from ...core.model import State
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


#: What only a run puts into a check's evidence: `gate run`, `ci run`, the scheduled whole-suite
#: run, or a unit_tests that a ci run covers. No flag or MCP argument sets one of them. The second
#: line is how the runs of older versions are known (all there is of one before 2026-10-11 is
#: `elapsed_s`).
_RUN_MARKS = ("ran_in", "ran_by", "scope", "covered_by",
              "cache_key", "ci_run", "command_digest", "elapsed_s")  # fmt: skip


def typed_by_hand(run) -> bool:
    """Is this record of a check (a `GateRecord` or `GateRun`) somebody's word, not a run's?"""
    return not any(mark in (run.evidence or {}) for mark in _RUN_MARKS)


def unanswered_failure(it, gate: str) -> str:
    """How the check ``gate`` stands failed, or "" (D-typed-results-do-not-count): its latest
    outcome is failed, or the one behind what says nothing of the code: a skip, a typed `partial`,
    a typed `passed`, whoever typed it, `unavailable`, typed or a run's, and a run that left out a
    test that had failed. Only a run that judged the code clears a failure."""
    behind = ""
    for run in reversed(it.runs_of(gate)):
        if run.outcome == "failed":
            return behind or "failed"
        if run.outcome == "skipped":
            behind = behind or "was skipped after a failed run"
        elif run.outcome == "unavailable" and not typed_by_hand(run):
            behind = behind or "failed, and the run after it could not judge the code"
        elif typed_by_hand(run):
            behind = behind or f"failed, and was then recorded {run.outcome} by hand"
        elif left := left_out(run):
            behind = behind or (
                f"failed, and the run after it left out {', '.join(left[:3])}, which held a "
                "failed test (`--full` runs every test)"
            )
        else:
            return ""
    return ""


def left_out(run) -> list[str]:
    """The files of failed tests that this run knew of and did not take (`ci_scope.Plan.owed`)."""
    scope = LB.value(run.evidence or {}, "ci_scope")
    owed = scope.get("after_failure") if isinstance(scope, dict) else None
    return [str(f) for f in owed.get("left_out") or ()] if isinstance(owed, dict) else []


def unanswered_tests(it, whole: Callable[[Any], list[str]] = lambda _stub: []) -> list[str]:
    """The ids of the failed ``ci`` and ``unit_tests`` runs of ``it`` that no later run has judged,
    ``ci`` first, no id twice (B-partial-after-failure-skips-failed-tests). A run that failed adds
    its own: one that stopped early, or cut a test, says nothing of the ones before; nor does a
    pass that somebody typed. ``whole``
    reads the blob a run kept its whole list in, when its evidence holds a sample."""
    found: list[str] = []
    for gate in ("ci", "unit_tests"):
        owed: list[str] = []
        for run in it.runs_of(gate) if it is not None else ():
            if run.outcome == "failed":
                ev = run.evidence or {}
                owed += whole(ev.get("failing_ids")) or [
                    str(i)
                    for key in ("failed_tests", "errored_tests")
                    for i in ev.get(key) or ()
                    if isinstance(i, str)
                ]
            elif run.outcome in ("passed", "partial") and not typed_by_hand(run):
                left = left_out(run)
                owed = [i for i in owed if file_of_test(i) in left]
        found += owed
    return list(dict.fromkeys(found))


def file_of_test(test_id: str) -> str:
    """The file of a test id as a run reports it: `tests/x.py::name`, or `... [setup]` behind it."""
    return test_id.split("::", 1)[0].split(" ", 1)[0]


def failed_ci_blockers(state: State, cfg: Config, item_id: str) -> list[str]:
    """Blockers for each `[gates].merge_blocked_by_failed` gate (default ci) that is FAILED,
    also behind a skip or a typed record: landing that is main going red (B23bd81462d). The way past is
    a run that passes: no `--force` and no approval is one."""
    it = state.items.get(item_id)
    if it is None:
        return []
    out = []
    for gate in cfg.gates.merge_blocked_by_failed:
        if not (what := unanswered_failure(it, gate)):
            continue
        out.append(
            f"{gate} {what}; landing it can turn the base red. Fix it and run "
            f"`ddflow gate run {item_id} {gate}` again so it passes; no approval lands it. If "
            f"{gate} cannot run here at all, `ddflow gate status {item_id}` has the reason: mend "
            f"that (a gate with no command: set `[gate.{gate}].command`), or run it where it can, or give the item to the operator: only a person may "
            f"change [gates].merge_blocked_by_failed."
        )
    return out


#: Outcomes that say a check gave no result: it could not run, or never ran.
_NO_RESULT = ("unavailable", "")


def checks_without_result(
    it, cfg: Config, unsettled: Iterable[str], rerun: Iterable[str] = ()
) -> dict[str, str]:
    """`[merge].checks` gate -> why `ddflow merge` needs an approval to land ``it``
    (D-merge-refuses-unrun-checks): it is one of ``unsettled`` (what the item's own pipeline
    still owes, `merge_force.unsettled_checks`) and failed, could not run or never ran, or its
    result settles nothing: a pass or partial typed by hand, whoever typed it, or a run's partial
    that ddflow did not accept (D-typed-results-do-not-count; an accepted one is not owed), or it
    was skipped on somebody's word: a skip the operator approved, or a chore's, is an answer. ``rerun``: gates the caller just ran.
    A failed ci does not come here: `failed_ci_blockers` refuses it before."""
    out = {}
    owed = set(unsettled) - set(rerun)
    for gate in cfg.merge.checks:
        if gate not in owed:
            continue
        outcome = it.gate_outcome(gate)
        if failure := unanswered_failure(it, gate):
            out[gate] = failure
        elif outcome in _NO_RESULT:
            out[gate] = outcome or "not run"
        elif outcome in ("passed", "partial") and typed_by_hand(it.gates[gate]):
            out[gate] = f"{outcome}, typed by hand"
        elif outcome == "partial":
            out[gate] = "partial, and not accepted"
        elif outcome == "skipped" and not LB.value(it.gates[gate].evidence or {}, "approval"):
            out[gate] = "skipped without an approval"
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
