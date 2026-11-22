"""The `[phases]` section: who a phase's `needs` bind and which need edges are floors
(D-phase-needs-scope-accepted-2026-11-11).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


@declare("phases")
@dataclass
class PhasesConfig:
    """Phase needs: scope of inheritance and the edges `phase lift` may not remove."""

    needs_apply_default: str = knob(
        "phase",
        doc="Who a NEW phase's `needs` bind when `phase add` gives no --needs-apply. 'phase' (default): the phase itself cannot start or close until they are done, and its tasks do not inherit them unless a task opts in (`inherit`). 'tasks': the tasks inherit too (the historical behaviour). Phases written before the flag keep inheriting until `update --set needs_apply=...` migrates them; `doctor` lists them.",
        choices=("phase", "tasks"),
        strictest=("tasks", "a phase's tasks wait on its needs"),
    )
    locked_needs: list[str] = knob(
        factory=list,
        doc="Need edges `phase lift` may not remove (a company floor): entries `item:need`, `*:need` or a bare need id. A lift of a listed edge is refused, naming this knob.",
    )
