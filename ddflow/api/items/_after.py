"""The state an update reads for its follow-up checks, folded at most once."""

from __future__ import annotations

from ...services import leases as L


class AfterState:
    """A lazily folded State for the checks that follow an update's appends.

    `_record_update` reads it up to three times (a stale wait to withdraw, the waiters the
    widening overtook, the expired leases it took files from); each read used to fold the
    whole log, most of a minute per `update --add-globs` on a loaded host
    (B-update-add-globs-slow).

    CONTRACT: ``get()`` answers the caller's PRE-update fold until `drop` is called. That is
    right for what other items and agents hold (the facts the checks about expired leases and
    one's own prior wait read: this update does not touch them). It is NOT the log as it is
    after this update's own appends: a caller that needs that (the waiters a widening overtook
    depend on the lease globs just written) calls `drop` first, and the next ``get()`` folds
    the log again. A withdrawal, which appends, drops it too."""

    def __init__(self, log, state=None) -> None:
        self._log = log
        #: The fold the caller decided from, under the append lock, before its own appends.
        self._state = state

    def get(self):
        if self._state is None:
            self._state = L._fold(self._log)
        return self._state

    def drop(self) -> None:
        """Forget the held state: the next `get` folds the log as it is now."""
        self._state = None
