"""Coalesced lease renewals (B-gap-log-scale).

A heartbeat that would move a lease's expiry by less than `[lease].renew_log_min_s` is not
written: lease renewals were 43% of the events of a real log and nothing but the newest of
a run matters to the fold. Soundness rests on two facts. The fold already takes only the
latest renewal of a lease (`renewed_at` moves forward only), so an unwritten one changes
nothing but how recent the newest WRITTEN one is, by less than the window; the window is
never wider than `grace_s` (`renew_window`), the slack a clone already allows, and an
observer times a foreign lease from when IT saw the renewal (`leaseclock`).

Pure: no I/O, no clock of its own.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ..core.events import Event


def renew_window(cfg: Any) -> int:
    """The window in force: `renew_log_min_s`, never wider than `heartbeat_s` (a project
    that heartbeats every second has asked to see each one) nor than `grace_s` (the slack
    the lease already allows for another clone's view, so an unwritten heartbeat can never
    move the expiry a clone computes by more than that)."""
    lease = cfg.lease
    return min(int(lease.renew_log_min_s), int(lease.heartbeat_s), int(lease.grace_s))


def local_window(cfg: Any) -> int:
    """The window when the heartbeat is ALSO kept in the local liveness file
    (`leaseclock.note_live`): `renew_log_local_s`, never wider than a third of `ttl_s` (a reader
    without the file times the lease from the last written renewal and keeps >= 2/3 of the TTL;
    and half of `[locks].snapshot_max_age_s`, so the write hook's lease snapshot, which only lease
    events refresh, stays fresh).
    0 falls back to `renew_window`."""
    lease = cfg.lease
    if int(lease.renew_log_min_s) <= 0:
        return 0  # `renew_log_min_s = 0` writes every heartbeat, whatever the local window
    if int(lease.renew_log_local_s) <= 0:
        return renew_window(cfg)  # explicitly off: the pre-throttle window
    wide = min(int(lease.renew_log_local_s), int(lease.ttl_s) // 3)
    locks = getattr(cfg, "locks", None)
    if locks is not None and locks.snapshot and int(locks.snapshot_max_age_s) > 0:
        # The write hook's lease snapshot is rewritten only by lease EVENTS: it must not go
        # stale (`[locks].snapshot_max_age_s`) between two written renewals.
        wide = min(wide, int(locks.snapshot_max_age_s) // 2)
    return wide  # a cap that rounds to 0 writes every heartbeat


def quiet_renewal(lease: Any, now: float, min_s: int, mine: str = "") -> bool:
    """True when a plain heartbeat of ``lease`` at ``now`` need not be written.

    Only a lease that is live without grace, not recorded expired, whose last written
    renewal is less than ``min_s`` old and not in the future, and that this clone owns
    (a lease with no recorded clone counts). ``min_s`` of 0 turns it off."""
    if min_s <= 0 or lease is None or getattr(lease, "expired_at", ""):
        return False
    clone = getattr(lease, "clone", "")
    if clone and clone != mine:
        return False
    # `_written_at`: the liveness overlay moves `renewed_at` to the newest heartbeat, but the
    # window counts from the last renewal on the record.
    age = now - getattr(lease, "_written_at", lease.renewed_at)
    return 0 <= age < min_s and lease.live(now)


def coalesced(events: Iterable[Event], min_s: int) -> list[Event]:
    """``events`` as they would have been written with a window of ``min_s``: a plain
    renewal (just `at` and `holder`) less than ``min_s`` after the previous written
    renewal or the acquisition of the same lease is left out. For tests and for measuring
    what coalescing saves on an existing log; the live path decides in `quiet_renewal`."""
    last: dict[tuple[str, str], float] = {}
    out: list[Event] = []
    for ev in events:
        key = (ev.subject, str(ev.data.get("holder", ev.agent)))
        if ev.kind == "lease.acquired":
            last[key] = float(ev.data.get("at", 0.0))
        elif (
            ev.kind == "lease.renewed"
            and set(ev.data) <= {"at", "holder", "schema"}
            and "at" in ev.data
        ):
            at = float(ev.data["at"])
            if key in last and 0 <= at - last[key] < min_s:
                continue
            last[key] = at
        out.append(ev)
    return out
