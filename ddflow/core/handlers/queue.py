"""The merge queue's record (CL-run-events): `queue.enqueued`, `queue.started`, `queue.finished`,
`queue.parked`.

The events are a record for the log, `ddflow history` and the metrics; the queue itself is the
integrator's machine-local files, so the fold changes nothing. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def _h(st: State, ev: Event) -> None:
    """Nothing to fold: the queue's state is its own files, the event is the record."""


QUEUE_HANDLERS = {
    "queue.enqueued": _h,
    "queue.started": _h,
    "queue.finished": _h,
    "queue.parked": _h,
}
