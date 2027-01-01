"""How a deferred `ci` pass is recorded (B-deferred-run-known-limits).

A `ci` run whose whole suite was left to the scheduled run (`ci_scope.Plan.deferred`) ran only the
guards and the tests it could name; so did one that cut reached tests at the budget (B8f8795491f). Its pass is therefore PARTIAL, never passed: the scheduled run
settles it (`services.deferred`). The marker is the ``deferred`` flag of the run's scope evidence,
which only a ddflow tool that ran the command can write (`Evidence.ci_scope`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ...core.clock import parse_ts
from .. import logblobs as LB

#: What the one who reads a deferred result does: a lane took it for a request to run the suite
#: (Bccb3adbd24).
GO_ON = "nothing more to run here: go on with the next gate"
REASON = (
    "the whole suite is deferred to the scheduled run ([ci].full_suite_interval_s): this run "
    f"passed the guards and the tests it could name, and awaits that run; {GO_ON}"
)


def cut_counts(reached: int, ran: int, cut: int) -> str:
    """How much of what a change reaches a selected run took: the one wording of the counts."""
    return f"{reached} test file(s) reached, {ran} run, {cut} cut"


def cut_reason(scope: Mapping[str, Any]) -> str:
    """Why a run that cut reached tests at the budget is not a pass ("" when it cut none)."""
    cut = int(scope.get("cut") or 0)
    if cut <= 0:
        return ""
    reached = int(scope.get("reached") or 0) or int(scope.get("selected") or 0) + cut
    return (
        f"{cut_counts(reached, reached - cut, cut)} at the budget ([gates].unit_tests_max_files): the "
        "tests it ran passed, the cut ones await the scheduled whole-suite run "
        f"([ci].full_suite_interval_s); {GO_ON}"
    )


def unchosen_reason(scope: Mapping[str, Any]) -> str:
    """Why a run that chose no test for its change is no ordinary partial ("" when it chose one). A
    file the change reaches may have run all the same, with the checks that every change runs (the
    guards, the whole-tree checks): it is counted. This comes first: the report keeps the first `[session].report_note_chars`."""
    why = str(scope.get("unchosen") or "")
    if not why:
        return ""
    reached, left = int(scope.get("reached") or 0), int(scope.get("cut") or 0)
    return (
        f"NO TEST WAS CHOSEN FOR THIS CHANGE: of {reached} test file(s) it reaches, {left} did not "
        f"run and {reached - left} ran with the checks every change runs, because {why}. Whether the change works, the "
        f"scheduled whole-suite run has to show ([ci].full_suite_interval_s); {GO_ON}"
    )


def narrowed_reason(scope: Mapping[str, Any]) -> str:
    """What a run says whose tests are a choice among many more ("" for any other): it judged a
    part, and the whole suite judges the change."""
    why = str(scope.get("narrowed") or "")
    if not why:
        return ""
    return (
        f"ONLY PART OF WHAT THIS CHANGE CAN BREAK WAS RUN: {int(scope.get('selected') or 0)} test "
        f"file(s) chosen, {int(scope.get('cut') or 0)} of the {int(scope.get('reached') or 0)} it "
        f"reaches not run, because {why}. Chosen first are the changed and declared tests, then "
        "those that failed most often before. The scheduled whole-suite run judges the rest "
        f"([ci].full_suite_interval_s); {GO_ON}"
    )


def is_deferred(scope: Mapping[str, Any] | None) -> bool:
    """Whether a run's scope evidence says its whole suite was left to the scheduled run."""
    return isinstance(scope, Mapping) and scope.get("deferred") is True


def settle_deferred(outcome: str, scope: Mapping[str, Any] | None) -> tuple[str, str]:
    """``(outcome, reason)`` of a ci run: a pass of a deferred run is partial; a failure, an
    unavailable run and every ordinary run keep their outcome."""
    if outcome == "passed" and is_deferred(scope):
        scope = scope or {}
        return "partial", narrowed_reason(scope) or unchosen_reason(scope) or cut_reason(
            scope
        ) or REASON
    return outcome, ""


#: Evidence of a unit_tests partial that is not covered by the scheduled run, but still owes it the
#: tests that did not run.
SUITE_OWED = "suite_owed"


def _owes_suite(item: Any) -> bool:
    rec = getattr(item, "gates", {}).get("unit_tests")
    return (
        rec is not None
        and rec.outcome == "partial"
        and (rec.evidence or {}).get(SUITE_OWED) is True
    )


def settle_unit_tests(outcome: str, scope: Any, evidence: dict[str, Any]) -> tuple[str, str]:
    """``(outcome, reason)`` of a unit_tests run of ``scope`` (`testscope.Scope`, None for a gate
    without one). A pass of tests that stood in for the whole suite is partial and marked
    ``deferred`` in ``evidence``: the scheduled run settles it. A baseline-red partial of them is
    marked `SUITE_OWED`: the acceptance of its red tests says nothing of the tests that did not
    run, so the merge still requests the run (Bd169c036a9), and the mark accepts nothing itself.
    Every other outcome is kept."""
    if scope is None or not getattr(scope, "deferred", False):
        return outcome, ""
    if outcome == "partial":
        evidence[SUITE_OWED] = True
        return outcome, "the whole suite is still owed to the scheduled run"
    if outcome != "passed":
        return outcome, ""
    evidence["deferred"] = True
    return (
        "partial",
        f"the tests it could name passed; it awaits the scheduled whole-suite run: {scope.why}",
    )


def awaits_deferred_run(item: Any, gate: str = "ci") -> bool:
    """Whether ``item``'s ``gate`` (ci or unit_tests) is a deferred partial: it awaits the
    scheduled whole-suite run (only such an item requests one)."""
    rec = getattr(item, "gates", {}).get(gate)
    if rec is None or rec.outcome != "partial":
        return False
    ev = rec.evidence or {}
    if gate == "ci":
        return is_deferred(LB.value(ev, "ci_scope"))
    # ran nothing and left it all, or passed the tests it could name and left the rest
    return ev.get("scope") == "deferred" or ev.get("deferred") is True


def settled_by_run(cfg: Any, item: Any, gate: str) -> bool:
    """Whether the scheduled whole-suite run, and nobody else, settles ``item``'s partial ``gate``: it
    awaits that run, and one is still scheduled (with the deferral off nothing would ever settle it).
    `complete` excuses such a gate, and `gate status` does not name it as the next step."""
    ours = gate in ("ci", "unit_tests")  # the only ones it settles (`gates_to_settle`)
    return ours and cfg.ci.full_suite_interval_s > 0 and awaits_deferred_run(item, gate)


def leaves_suite_to_run(item: Any) -> bool:
    """Whether ``item`` needs the scheduled whole-suite run: its ci or its unit_tests gate was left
    to it. The merge requests the run for such an item; without it nothing would settle the gate."""
    return _owes_suite(item) or any(awaits_deferred_run(item, g) for g in ("ci", "unit_tests"))


#: The record of a red-main proof that deferred the suite of an item whose ci did not run: not
#: a pipeline gate and not a ci result, only what the request store is rebuilt from.
RED_PROOF_GATE = "deferred_run"


def awaits_red_proof_run(item: Any) -> bool:
    """Whether ``item`` carries a red-proof deferral record that the scheduled run has not
    settled (the run records the item's ci with the ``deferred-run`` scope)."""
    rec = getattr(item, "gates", {}).get(RED_PROOF_GATE)
    if rec is None or rec.outcome != "partial" or (rec.evidence or {}).get("red_proof") is not True:
        return False
    ci = item.gates.get("ci")
    scope = (LB.value(ci.evidence or {}, "ci_scope") or {}) if ci is not None else {}
    covered = isinstance(scope, Mapping) and scope.get("scope") == "deferred-run"
    if not covered or ci is None:
        return True
    landed = (rec.evidence or {}).get("sha")
    if landed:  # the record names its landing: only a run that settled that landing settles it
        return landed != scope.get("sha")
    # an older record names no landing: a settlement older than the record is an earlier one
    return not _not_before(ci.at, rec.at)


def gates_to_settle(item: Any) -> list[str]:
    """The gates the scheduled run records for ``item`` (None: an item it cannot look up): the
    ones left to it. A ci that passed keeps its record: with nothing left any more (the request
    outlived the gate it was for, B98716017cf) nothing is recorded. An item with no ci verdict and
    nothing marked gets the run's as its ci."""
    if item is None:
        return ["ci"]
    unit = ["unit_tests"] if awaits_deferred_run(item, "unit_tests") or _owes_suite(item) else []
    if awaits_deferred_run(item) or awaits_red_proof_run(item):
        return ["ci", *unit]
    ci = getattr(item, "gates", {}).get("ci")
    return unit or ([] if ci is not None and ci.outcome == "passed" else ["ci"])


def _when(text: str) -> datetime | None:
    """An ISO-8601 time (``Z`` or ``z`` for UTC, any precision; a time with no zone is UTC) read by
    the shared clock; None when it cannot be read."""
    try:
        return parse_ts(text.upper() if text.endswith("z") else text, strip=True)
    except (ValueError, TypeError):
        return None


def _not_before(at: str, other: str) -> bool:
    """Whether the time ``at`` is not earlier than ``other``. A time that cannot be read is not
    known to be later: the answer is False, so the request is rebuilt (a rebuild is idempotent)."""
    a, b = _when(at), _when(other)
    if a is None or b is None:
        return False
    return a >= b
