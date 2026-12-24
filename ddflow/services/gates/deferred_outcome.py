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

REASON = (
    "the whole suite is deferred to the scheduled run ([ci].full_suite_interval_s): this run "
    "passed the guards and the tests it could name, and awaits that run"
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
        "([ci].full_suite_interval_s)"
    )


def is_deferred(scope: Mapping[str, Any] | None) -> bool:
    """Whether a run's scope evidence says its whole suite was left to the scheduled run."""
    return isinstance(scope, Mapping) and scope.get("deferred") is True


def settle_deferred(outcome: str, scope: Mapping[str, Any] | None) -> tuple[str, str]:
    """``(outcome, reason)`` of a ci run: a pass of a deferred run is partial; a failure, an
    unavailable run and every ordinary run keep their outcome."""
    if outcome == "passed" and is_deferred(scope):
        return "partial", cut_reason(scope or {}) or REASON
    return outcome, ""


def settle_unit_tests(outcome: str, scope: Any, evidence: dict[str, Any]) -> tuple[str, str]:
    """``(outcome, reason)`` of a unit_tests run of ``scope`` (`testscope.Scope`, None for a gate
    without one). A pass of tests that stood in for the whole suite is partial and marked
    ``deferred`` in ``evidence``: the scheduled run settles it. Every other outcome is kept and
    not marked, a baseline-red partial included (that one is a person's to accept)."""
    if outcome != "passed" or scope is None or not getattr(scope, "deferred", False):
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


def leaves_suite_to_run(item: Any) -> bool:
    """Whether ``item`` needs the scheduled whole-suite run: its ci or its unit_tests gate was left
    to it. The merge requests the run for such an item; without it nothing would settle the gate."""
    return any(awaits_deferred_run(item, gate) for gate in ("ci", "unit_tests"))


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
    ones left to it. A ci that passed its own selection keeps that record when only unit_tests
    was left; with nothing marked, ci is what the run speaks for, as before."""
    unit = item is not None and awaits_deferred_run(item, "unit_tests")
    if not unit:
        return ["ci"]
    own_ci = awaits_deferred_run(item) or awaits_red_proof_run(item)
    return ["ci", "unit_tests"] if own_ci else ["unit_tests"]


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
