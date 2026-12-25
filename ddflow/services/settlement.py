"""Is a gate record the scheduled whole-suite run's own result, for a gate that was left to it?

A completed item refuses records: its gates are what it was completed on. A gate left to the scheduled
run is the exception: the item was completed on the promise of that run's result, so the result may be
written on it (Be2e5635e6f). Nothing else may use the exception: ``ran_by`` is written by a ddflow run
only, and the gate must carry the mark that it was left.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .gates.deferred_outcome import (
    SUITE_OWED,
    awaits_deferred_run,
    awaits_red_proof_run,
)


def left_to_run(item: Any, gate: str) -> bool:
    """Whether ``item``'s ``gate`` is marked as left to the scheduled whole-suite run."""
    if gate == "ci":
        return awaits_deferred_run(item) or awaits_red_proof_run(item)
    rec = getattr(item, "gates", {}).get(gate)
    owed = rec is not None and rec.outcome == "partial" and (rec.evidence or {}).get(SUITE_OWED)
    return gate == "unit_tests" and (awaits_deferred_run(item, gate) or owed is True)


def is_settlement(item: Any, gate: str, ran_by: str, scope: Mapping[str, Any] | None) -> bool:
    """Whether a record of ``gate`` is that run's result: written by a ddflow run (``ran_by``), with
    the run's scope, for a gate left to it."""
    return (
        bool(ran_by)
        and isinstance(scope, Mapping)
        and scope.get("scope") == "deferred-run"
        and item is not None
        and left_to_run(item, gate)
    )
