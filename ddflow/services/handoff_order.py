"""The order of the handoff pack's FLEET and RESUME sections (B17de0f371d).

After a restart the lead needs the live and just-died lanes first. The fleet registry is history
(every agent ever seen, 1,763 of them on one project), sorted by class then recency, so stopped
ghosts from weeks ago led the listing and the live lanes sat at the bottom behind a cut. Here:

* a GHOST is an agent holding no live lease and silent (no event, no heartbeat) for
  ``[lanes] ghost_after_s`` (0: none): the rule the lanes view applies. Ghosts are left out and
  counted by class, never shown and never silently dropped;
* the rest are grouped: dead-with-a-live-lease first (the holder went quiet, the lease still runs:
  its owner can resume it at once), then live, then stopped inside the TTL, idle, finished;
* inside a group the most recently heard from comes first.

Pure: a function of the entries, the config and a clock reading.
"""

from __future__ import annotations

from collections.abc import Sequence

from ..config import Config
from . import fleet as FL

#: Group rank of an entry in the listing (lower first).
DEAD_LIVE_LEASE, LIVE, STOPPED, IDLE, DONE = 0, 1, 2, 3, 4


def silent_s(e: FL.Entry, now: float) -> float:
    """Seconds since the agent last wrote an event or a heartbeat (``now`` when it never did)."""
    return max(0.0, now - max(e.last_event, e.heartbeat))


def dead_with_live_lease(e: FL.Entry, cfg: Config, now: float) -> bool:
    """It holds a live lease but has stopped (the ledger says stopped or stale), or has been quiet
    longer than ``[lanes] idle_s`` while the lease still runs: a restart looks exactly like this."""
    if e.lease_s <= 0:
        return False
    if e.cls in (FL.STALLED, FL.FAILED):
        return True
    idle = int(cfg.lanes.idle_s)
    return idle > 0 and silent_s(e, now) >= idle


def is_ghost(e: FL.Entry, cfg: Config, now: float) -> bool:
    """Free (no live lease) and silent for ``[lanes] ghost_after_s`` (0: never)."""
    limit = int(cfg.lanes.ghost_after_s)
    return limit > 0 and e.lease_s <= 0 and silent_s(e, now) >= limit


def rank(e: FL.Entry, cfg: Config, now: float) -> int:
    if dead_with_live_lease(e, cfg, now):
        return DEAD_LIVE_LEASE
    if e.cls == FL.WORKING:
        return LIVE
    if e.cls in (FL.STALLED, FL.FAILED):
        return STOPPED
    return IDLE if e.cls == FL.IDLE else DONE


def arrange(
    entries: Sequence[FL.Entry], cfg: Config, now: float
) -> tuple[list[FL.Entry], dict[str, int], set[str]]:
    """(the entries to list in order, the ghosts counted by class, the ghost names)."""
    shown: list[FL.Entry] = []
    hidden: dict[str, int] = {}
    ghosts: set[str] = set()
    for e in entries:
        if is_ghost(e, cfg, now):
            hidden[e.cls] = hidden.get(e.cls, 0) + 1
            ghosts.add(e.name)
        else:
            shown.append(e)
    shown.sort(key=lambda e: (rank(e, cfg, now), silent_s(e, now), e.name))
    return shown, hidden, ghosts
