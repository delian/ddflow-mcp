"""The merge queue's life in the event log (CL-run-events): `queue.enqueued`, `queue.started`,
`queue.finished` (landed) and `queue.parked`.

The queue itself is machine-local files (`.ddflow/local/mergequeue`, never committed), so before
these events the committed log could not say how many items used the queue or how long they
waited. The subject is the item (also repeated as the ``item`` field, so a reader of the payload alone knows it); every event carries the entry's ``seq`` and ``agent``. The
records are written by the API layer (the one that holds the log) and fold into nothing: a
reader (`ddflow metrics`, the lanes ledger) reads the events themselves. Never raises: a record
that cannot be written must not stop the line."""

from __future__ import annotations

import contextlib
from typing import Any

from .mergequeue import Entry

KINDS = ("queue.enqueued", "queue.started", "queue.finished", "queue.parked")
#: Reasons are cut here (a queue reason can carry a whole check's tail); a record, not a log.
REASON_MAX = 300


def emit(log: Any, kind: str, entry: Entry, **data: Any) -> None:
    """Append one queue event for ``entry``."""
    if "reason" in data:
        data["reason"] = str(data["reason"])[:REASON_MAX]
    with contextlib.suppress(Exception):
        log.append(
            kind, entry.item, {"item": entry.item, "seq": entry.seq, "agent": entry.agent, **data}
        )
