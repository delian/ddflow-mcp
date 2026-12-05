"""How a deferred `ci` pass is recorded (B-deferred-run-known-limits).

A `ci` run whose whole suite was left to the scheduled run (`ci_scope.Plan.deferred`) ran only the
guards and the tests it could name. Its pass is therefore PARTIAL, never passed: the scheduled run
settles it (`services.deferred`). The marker is the ``deferred`` flag of the run's scope evidence,
which only a ddflow tool that ran the command can write (`Evidence.ci_scope`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REASON = (
    "the whole suite is deferred to the scheduled run ([ci].full_suite_interval_s): this run "
    "passed the guards and the tests it could name, and awaits that run"
)


def is_deferred(scope: Mapping[str, Any] | None) -> bool:
    """Whether a run's scope evidence says its whole suite was left to the scheduled run."""
    return bool(scope) and scope.get("deferred") is True


def settle_deferred(outcome: str, scope: Mapping[str, Any] | None) -> tuple[str, str]:
    """``(outcome, reason)`` of a ci run: a pass of a deferred run is partial; a failure, an
    unavailable run and every ordinary run keep their outcome."""
    if outcome == "passed" and is_deferred(scope):
        return "partial", REASON
    return outcome, ""


def awaits_deferred_run(item: Any, gate: str = "ci") -> bool:
    """Whether ``item``'s ``gate`` (ci or unit_tests) is a deferred partial: it awaits the
    scheduled whole-suite run (only such an item requests one)."""
    rec = getattr(item, "gates", {}).get(gate)
    if rec is None or rec.outcome != "partial":
        return False
    ev = rec.evidence or {}
    if gate == "ci":
        return is_deferred(ev.get("ci_scope"))
    return ev.get("scope") == "deferred"
