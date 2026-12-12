"""The fold of the lane run records: `lane.ended` and the `lane.budget_*` / `lane.cap_unenforced`
kinds (XA-lane-end-record) and `lane.owned`, a lane's control-session owner and epoch (RS-owner-epoch).

They are records for the log, `ddflow lanes` and `ddflow metrics swarm`, which read the events
themselves (the ledger and the cost sum are pure functions of the log); nothing in the
folded state changes. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def h_lane_record(st: State, ev: Event) -> None:
    """Nothing to fold: the ledger reads these events directly."""


LANE_HANDLERS = {
    "lane.ended": h_lane_record,
    "lane.exit_reported": h_lane_record,
    "lane.budget_warned": h_lane_record,
    "lane.budget_stopped": h_lane_record,
    "lane.cap_unenforced": h_lane_record,
    # first writer: services/lanes/owner.py (`ddflow claim`, `ddflow lanes adopt`); read by
    # `lanes owners` and the stale-owner fence, folded into nothing (RS-owner-epoch)
    "lane.owned": h_lane_record,
    "lane.assigned": h_lane_record,
    # first writer: api/lane_foreign_ids.py (CP-foreign-ids); read by the lane ledger, folded into nothing
    "lane.foreign_id": h_lane_record,
    "lane.chain.advanced": h_lane_record,
    "lane.chain.ended": h_lane_record,
    # first writer: services/resume_plan_act.py (a session start); read by the per-lane hourly cap
    # and the plan (RS-session-start-resume), folded into nothing
    "lane.resume": h_lane_record,
    # first writer: services/restart_settle.py (the health pass after a boot id change); read by
    # nothing yet, folded into nothing (RS-maintenance-window)
    "host.restarted": h_lane_record,
}
