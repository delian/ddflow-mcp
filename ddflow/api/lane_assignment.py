"""The common write path for assigning a controller's ordered lane chain."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import outcome as O
from ..core.records import State
from ..services.lanes import owner as OW
from ..services.lanes.chain_records import ASSIGNED, Assignment, ChainLedger
from ..services.lanes.safe import VALUE_CAP, safe
from ..services.leaseclock import localize
from ..services.logview import log_view, view_events, view_state
from ._base import _load
from .lanes_owner import _live_lease

KIND = "lane.assign"


def _result(lane: str, assignment: Assignment) -> O.Outcome:
    return O.ok(
        KIND,
        lane=lane,
        text=f"Assigned {' > '.join(assignment.chain)} to lane {lane}.",
        **assignment.display(),
    )


def _chain_problem(st: State, ledger: ChainLedger, lane: str, chain: tuple[str, ...]) -> str:
    for item in chain:
        found = st.items.get(item)
        if found is None or not found.is_work or found.removed or found.terminal:
            return f"{item} is not an unfinished work item"
    requested = set(chain)
    for name, other in ledger.by_lane.items():
        if name != lane and other.next_item and requested.intersection(other.chain[other.cursor :]):
            return f"an item already belongs to the unfinished chain for {safe(name)}"
    return ""


def _request_problem(cfg: Config, lane: str, chain: tuple[str, ...], handle: str) -> str:
    if not cfg.lanes.chain_ledger:
        return "[lanes].chain_ledger is off"
    if not lane or safe(lane) != lane or any(c.isspace() for c in lane):
        return "give a plain nonempty lane id"
    if not chain or len(chain) != len(set(chain)) or len(chain) > cfg.lanes.chain_max_items:
        return f"give 1 to {cfg.lanes.chain_max_items} distinct ordered item ids"
    if len(handle) > VALUE_CAP or any(c.isspace() for c in handle):
        return "give an opaque one-line harness handle"
    return ""


def lane_assign(
    repo: Path, lane: str, items: str, *, handle: str = "", agent: str = ""
) -> O.Outcome:
    """Assign once under the append lock, with no change to leases or processes."""
    lane = lane.strip()
    chain = tuple(items.replace(",", " ").split())
    log, cfg, _st = _load(repo, agent)
    if problem := _request_problem(cfg, lane, chain, handle):
        return O.refused(KIND, problem)

    here = OW.current_instance(cfg)
    controller = (here.session if here else "") or log.agent_id
    payload = {"chain": list(chain), "controller": controller, "handle": handle}

    def decide() -> tuple[State, ChainLedger, OW.Owned | None]:
        events = view_events(log)  # before the state: a catch-up puts leases back as folded
        current = localize(view_state(log), log, CLOCK.wall())
        return current, ChainLedger.from_events(events), OW.latest(events).get(lane)

    with log_view(), log.decide_then_append(decide) as (st, ledger, owner):
        if owner and (here is None or not OW._same(owner, here)):
            return O.refused(KIND, f"{lane} belongs to another controller", lane=lane)
        if owner is None and log.agent_id != lane and _live_lease(st, cfg, lane, CLOCK.wall()):
            return O.refused(KIND, f"{lane} has a live lease and no verified controller", lane=lane)
        previous = ledger.by_lane.get(lane)
        if previous and previous.next_item:
            committed = log.redact_data(ASSIGNED, payload)
            if (previous.controller, previous.chain, previous.handle) == (
                committed["controller"],
                tuple(committed["chain"]),
                committed["handle"],
            ):
                return _result(lane, previous)
            return O.refused(KIND, f"{lane} already has an unfinished chain", lane=lane)
        if problem := _chain_problem(st, ledger, lane, chain):
            return O.refused(KIND, problem, lane=lane)
        event = log.append(ASSIGNED, lane, payload)
    assignment = Assignment.from_event(event)
    assert assignment is not None  # This API supplied the assignment's typed fields.
    return _result(lane, assignment)
