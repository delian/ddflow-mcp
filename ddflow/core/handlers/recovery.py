"""Pure recovery-attempt folding, keyed by the exact lease event, never by apply count.

I/O belongs to the log and its caller. Replaying identical resumes never extends grace or
spends another attempt. Timestamp parsing is timestamp-data handling, not a clock lookup.
"""

from __future__ import annotations

from .. import clock
from ..events import RECOVERY_RESUMED_KIND, Event
from ..records import State


def attempts_of(st: State) -> dict[str, dict[str, float | None]]:
    """item -> exact lease-event identifier -> first observed attempt epoch (or unknown)."""
    return st.__dict__.setdefault("recovery_attempts", {})


def merge_legacy_attempts(st, events) -> dict[str, dict[str, float | None]]:
    """Merge legacy expiry into a folded state, without folding the whole log twice."""
    entries = {item: dict(rows) for item, rows in attempts_of(st).items()}
    for event in events:
        if event.kind != "lease.expired":
            continue
        lease_event = event.data.get("event") or event.id
        entries.setdefault(event.subject, {}).setdefault(lease_event, resumed_at(event))
    return entries


def epoch(value) -> float | None:
    """Parse a timezone-aware ISO timestamp; never guess the meaning of an unknown time."""
    if not isinstance(value, str) or not value:
        return None
    return clock.epoch(value, naive="refuse", default=None)


def resumed_at(event: Event) -> float | None:
    """The attempt time, using an explicitly recorded action time when present."""
    return epoch(event.data.get("at") or event.ts)


def _h_recovery_resumed(st: State, event: Event) -> None:
    lease = event.data.get("lease")
    if not isinstance(lease, str) or not lease:
        return
    row = attempts_of(st).setdefault(event.subject, {})
    # The same effect seen through another clone/retry is still one attempt, and cannot
    # slide its grace deadline forward by touching a newer attempt with the same lease id.
    row.setdefault(lease, resumed_at(event))


RECOVERY_HANDLERS = {RECOVERY_RESUMED_KIND: _h_recovery_resumed}
