"""Reuse a freed lane (LC-reuse): after release-at-enqueue, the lane takes the next item.

A release at enqueue (`services.lanerelease`) ends the agent's lease and tells its inbox it
may claim the next item (`lanerelease.ready_text`); the lanes view shows that freed lane as
idle-with-ready-work once ready work exists (`services.lanes.states`). This module is the one
place that names a ready chain successor. The callers supply their own ready set for any
recommendation. The module also measures the merge rate for the phase baseline.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ...config import Config
from ...core.clock import epoch
from ...core.events import Event
from .. import mergequeue as MQ
from . import states as S
from .chain_records import Assignment, ChainLedger
from .ledger import Lane
from .safe import safe

#: The event kind a merged item records: one per item that landed.
MERGED_KIND = "worktree.merged"
_SECONDS_PER_HOUR = 3600.0


def merged_per_hour(events: Iterable[Event], window_s: float, now: float) -> float:
    """Merged items per hour over the trailing ``window_s`` ending at ``now``: the
    ``worktree.merged`` events inside that window, scaled to an hour. The rate decays
    as older merges leave the window defined by the caller's clock. A nonpositive
    window raises ValueError."""
    if window_s <= 0:
        raise ValueError("window_s must be positive")
    evs = list(events)
    count = sum(1 for e in evs if e.kind == MERGED_KIND and 0.0 <= now - epoch(e.ts) <= window_s)
    return count * (_SECONDS_PER_HOUR / window_s)


@dataclass(frozen=True)
class ChainStep:
    assignment: Assignment
    position: int
    item: str = ""

    def explanation(self) -> str:
        chain_id = safe(self.assignment.id)
        if not self.item:
            return f"chain {chain_id} ended: {self.assignment.cause or 'exhausted'}"
        return (
            f"{safe(self.item)} is next in chain {chain_id}, step "
            f"{self.position + 1} of {len(self.assignment.chain)}"
        )


def next_for(
    repo: Path,
    cfg: Config,
    events: Iterable[Event],
    lane: str,
    ready: Collection[str],
    *,
    releasing: str = "",
) -> ChainStep | None:
    """Show the lane's ready chain step, or its recorded end, without changing the cursor.

    A live merge-queue entry holds custody of a released item while it waits to land.
    Only an item in the caller's ready set can be suggested. If a queue entry parks
    or is removed, its item is considered at its recorded position again.
    """
    if not (cfg.lanes.chain_ledger and cfg.lanes.chain_sticky):
        return None
    ledger = ChainLedger.from_events(events)
    assignment = ledger.by_lane.get(lane)
    if assignment is None or (releasing and releasing not in assignment.chain):
        return None
    if not assignment.next_item:
        return ChainStep(assignment, assignment.cursor)
    handed_over = {entry.item for entry in MQ.live(repo) if entry.released and entry.lane == lane}
    for position, item in enumerate(assignment.chain[assignment.cursor :], assignment.cursor):
        if item in handed_over or item in ledger.completed:
            continue
        return ChainStep(assignment, position, item) if item in ready else None
    return None


def released(lanes: Sequence[Lane]) -> list[Lane]:
    """The lanes freed to idle (released or idle-with-ready-work): what ``ddflow lanes``
    shows as a released lane, in ledger order."""
    return [ln for ln in lanes if ln.state in S.FREE]
