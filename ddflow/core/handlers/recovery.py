"""Pure recovery-attempt folding, keyed by the exact lease event, never by apply count.

I/O belongs to the log and its caller. Replaying identical resumes never extends grace or
spends another attempt. Timestamp parsing is timestamp-data handling, not a clock lookup.
"""

from __future__ import annotations

from datetime import datetime

from ..events import RECOVERY_RESUMED_KIND, Event
from ..records import State


def attempts_of(st: State) -> dict[str, dict[str, float | None]]:
    """item -> exact lease-event identifier -> first observed attempt epoch (or unknown)."""
    return st.__dict__.setdefault("recovery_attempts", {})


def epoch(value) -> float | None:
    """Parse a timezone-aware ISO timestamp; never guess the meaning of an unknown time."""
    if not isinstance(value, str) or not value:
        return None
    try:
        point = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return point.timestamp() if point.tzinfo is not None else None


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
