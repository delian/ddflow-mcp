"""Phase needs: the audited lift of one edge (D-phase-needs-scope-accepted-2026-11-11).

`phase lift <id> --need <id> --reason ...` removes ONE edge from an item's `needs` with a
recorded decision and a `phase.need_lifted` event; the doctor lists every active lift and
`--undo` puts the edge back. An edge a company marked a floor
(`[phases].locked_needs`) cannot be lifted. The pure rules live in
`core.graph_needs`; this is the write side.
"""

from __future__ import annotations

from pathlib import Path

import ddflow.api._dedupe as DD

from ..core import graph_needs as GN
from ..core import outcome as O
from ._base import _load
from .decisions import Draft, decision_add

KIND = "phase.need_lifted"


def phase_lift(
    repo: Path,
    item: str,
    *,
    need: str = "",
    reason: str = "",
    undo: bool = False,
    agent: str = "",
) -> O.Outcome:
    """Lift (or, with ``undo``, restore) the edge ``item -> need``, with a reason."""
    log, cfg, st = _load(repo, agent)
    it = st.items.get(item)
    if it is None or it.removed:
        return O.failed(KIND, f"no such item {item!r}", id=item)
    if not need:
        return O.failed(KIND, "--need names the edge to lift", id=item)
    if not reason.strip():
        return O.refused(
            KIND,
            "a lift needs a --reason: it removes a dependency on purpose and the log keeps why",
            id=item,
        )
    if undo:
        if need not in it.lifted_needs:
            return O.nothing(KIND, f"{item} has no lifted edge to {need}", id=item)
    else:
        if GN.locked(list(cfg.phases.locked_needs), item, need):
            return O.refused(
                KIND,
                f"{item} -> {need} is a floor ([phases].locked_needs): it cannot be lifted",
                id=item,
            )
        if need not in it.needs:
            return O.failed(KIND, f"{item} does not need {need}", id=item)
    did = ""
    if not undo:
        dec = decision_add(
            repo,
            Draft(
                title=f"Lift need {need} from {item}",
                decision=f"{item} no longer waits on {need}. Reason: {reason}",
                tags="phase-lift",
                item=item,
                by=agent,
                answer=DD.Answer("new"),
            ),
            agent=agent,
        )
        if not dec.ok:
            return O.failed(
                KIND, f"the lift's decision could not be recorded: {dec.reason}", id=item
            )
        did = str(dec.data.get("id", ""))
    log.append(KIND, item, {"need": need, "reason": reason, "undo": undo, "decision": did})
    return O.ok(KIND, id=item, need=need, why=reason, undo=undo, decision=did)
