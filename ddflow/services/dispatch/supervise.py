"""The controller's supervision inputs for a dispatch pass.

A recorded landing requests another planning pass. The existing parking service checks
restore conditions, and the merge queue remains the source of landing order. The
controller decides when to run the planner and executes any admitted resume through
the existing claim and launch path.
"""

from __future__ import annotations

from collections.abc import Sequence, Set
from dataclasses import dataclass
from pathlib import Path

from ...config import Config
from ...core.events import Event
from ...core.records import State
from .. import mergequeue, parking


@dataclass(frozen=True)
class Resume:
    item: str
    lane: str
    worktree: str
    why: str
    requires_inspection: bool


@dataclass(frozen=True)
class Supervision:
    resumes: tuple[Resume, ...]
    merge_order: tuple[str, ...]
    tick_after: Event | None


def _resume_candidates(
    state: State, cfg: Config, now: float, stopped_lanes: Set[str]
) -> tuple[Resume, ...]:
    if cfg.lanes.auto_resume == "off" or not stopped_lanes:
        return ()
    busy = {lease.holder for lease in state.active_leases(now, cfg.lease.grace_s).values()}
    available = set(stopped_lanes) - busy
    resumes = []
    for row, standing in parking.queue(state, cfg, now):
        if not standing.ready:
            break  # the queue lists ready parks first
        item, lane = row["item"], row["holder"]
        if lane not in available or not row["worktree"] or state.items[item].merged_sha:
            continue
        resumes.append(Resume(item, lane, row["worktree"], standing.why, bool(row["dirty"])))
        available.remove(lane)
        if not available:
            break
    return tuple(resumes)


def _last_landing(state: State, events: Sequence[Event]) -> Event | None:
    for event in reversed(events):
        if event.kind != "worktree.merged":
            continue
        item = state.items.get(event.subject)
        if item is not None and not item.removed and item.merged_sha:
            if item.merged_sha == event.data.get("sha"):
                return event
    return None


def supervise(
    repo: Path,
    state: State,
    cfg: Config,
    now: float,
    *,
    stopped_lanes: Set[str],
    landings: Sequence[Event] = (),
) -> Supervision:
    """Inspect stopped lanes owned by this controller and its newly observed event batch.

    Pass the events since the last observed cursor in log order. A batch of successful
    landings requires one fresh tick. Resume candidates are ordered oldest first and
    still need normal scheduler admission. The queue is advisory here, including when
    a different controller is integrating its head.
    """
    return Supervision(
        _resume_candidates(state, cfg, now, stopped_lanes),
        tuple(entry.item for entry in mergequeue.live(repo)),
        _last_landing(state, landings),
    )
