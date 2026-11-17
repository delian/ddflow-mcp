"""The wake delivery record (CO-wake-sinks): `wake.sent`, `wake.failed`, `wake.unavailable`.

The events are a record for the log and `ddflow history`; the delivery itself is the sink's
effect, so the fold changes nothing. Pure. The record keeps the bounded reason and (on
`failed`) why, never the payload: a wake must not leave the payload in the committed log."""

from __future__ import annotations

from ..events import Event
from ..records import State


def _h(st: State, ev: Event) -> None:
    """Nothing to fold: the delivery is the sink's effect, the event is the record."""


WAKE_HANDLERS = {"wake.sent": _h, "wake.failed": _h, "wake.unavailable": _h}
