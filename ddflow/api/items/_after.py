"""The state of the log after an update's own appends, folded at most once."""

from __future__ import annotations

from ...services import leases as L


class AfterState:
    """The state of the log after an update's own appends, folded at most once.

    `_record_update` reads it three times (a stale wait to withdraw, the waiters the widening
    overtook, the expired leases it took files from) and each read folded the whole log: on a
    loaded host with a log of hundreds of thousands of events that was most of a minute per
    `update --add-globs` (B-update-add-globs-slow). Nothing between the reads appends except a
    withdrawal, which calls `drop`; a drop is the only thing that makes the next read fold
    again, so the answer is always the log as it is now."""

    def __init__(self, log, state=None) -> None:
        self._log = log
        #: The fold the caller decided from, under the same lock: what the log held when
        #: the update was judged, and every other agent's state in it is still current.
        self._state = state

    def get(self):
        if self._state is None:
            self._state = L._fold(self._log)
        return self._state

    def drop(self) -> None:
        self._state = None
