"""The write path for a lane's foreign id: a handle another system gave it (CP-foreign-ids)."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services.lanes import foreign_ids as FI
from ..services.lanes import owner as OW
from ..services.lanes.safe import safe
from ..services.leaseclock import localize
from ..services.logview import log_view, view_events, view_state
from ._base import _load
from .lanes_owner import _live_lease

KIND = "lane.foreign_id"


def lane_foreign_id(
    repo: Path, lane: str, backend: str, kind: str, value: str, *, agent: str = ""
) -> O.Outcome:
    """Record ``backend``'s ``kind`` handle ``value`` on ``lane`` once, under the append lock.

    Starts, stops and touches nothing: the value is data from another system, so it is checked
    (`foreign_ids.problem`), redacted like any text, and never used as a path or command. The
    same latest value is a no-op; a lane owned by another controller refuses."""
    lane, backend, kind = lane.strip(), backend.strip(), kind.strip()
    log, cfg, _st = _load(repo, agent)
    if not lane or safe(lane) != lane or any(c.isspace() for c in lane):
        return O.refused(KIND, "give a plain nonempty lane id")
    if bad := FI.problem(backend, kind, value):
        return O.refused(KIND, bad, lane=lane)
    data = FI.payload(backend, kind, value)
    if log.redact_data(FI.KIND, data)["value"] != value:
        return O.refused(KIND, "the value looks like a secret or a private path", lane=lane)
    here = OW.current_instance(cfg)

    def decide():
        events = view_events(log)  # before the state: a catch-up puts leases back as folded
        current = localize(view_state(log), log, CLOCK.wall())
        return current, events, OW.latest(events).get(lane)

    with log_view(), log.decide_then_append(decide) as (st, events, owner):
        if owner and (here is None or not OW._same(owner, here)):
            return O.refused(KIND, f"{lane} belongs to another controller", lane=lane)
        if owner is None and log.agent_id != lane and _live_lease(st, cfg, lane, CLOCK.wall()):
            return O.refused(KIND, f"{lane} has a live lease and no verified controller", lane=lane)
        current = {(f.backend, f.kind): f.value for f in FI.ledger(events).get(lane, ())}
        same = current.get((backend, kind)) == value
        if not same:
            log.append(FI.KIND, lane, data)
    ids = FI.ledger(log.read_all(), cfg.lanes.foreign_ids_max).get(lane, ())
    return O.ok(
        KIND,
        lane=lane,
        text=f"Recorded {backend}/{kind} on lane {lane}.",
        foreign_ids=[f.display() for f in ids],
    )
