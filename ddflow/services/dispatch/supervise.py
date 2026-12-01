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
    """Advice for one parked item. Dispatch determines its execution policy separately."""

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


def _last_landing(events: Sequence[Event]) -> Event | None:
    for event in reversed(events):
        if event.kind != "worktree.merged":
            continue
        sha = event.data.get("sha")
        if isinstance(sha, str) and sha:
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

    Pass the events since the last observed cursor in log order. A recorded landing
    requests a fresh tick even when the folded state has yet to observe it. Resume
    candidates are ordered oldest first.
    `lanes.auto_resume` controls whether they are advised. The controller's dispatch
    action policy and scheduler admission determine how the advice can be acted on.
    Queue order is advisory here, including when a peer is integrating its head.
    """
    return Supervision(
        _resume_candidates(state, cfg, now, stopped_lanes),
        tuple(entry.item for entry in mergequeue.live(repo)),
        _last_landing(landings),
    )
