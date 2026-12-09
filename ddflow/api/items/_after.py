"""The state an update reads for its follow-up checks, folded at most once."""

from __future__ import annotations

from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core.globs import overlap as globs_overlap
from ...services import leases as L
from ...services import waiting as WG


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


def overtaken_waiters(
    log, cfg, old_globs: list[str], accepted: list[str] | None, view: AfterState
) -> list[dict[str, Any]]:
    """The standing waiters a just-applied widening overtook (B-widen-over-standing-wait-silent).

    Only a waiter is "overtaken" that a NEWLY-granted glob now blocks and that the item's
    OLD globs did not already block for that same ask: a waiter already waiting on a held
    glob, or one a wider glob would only re-state, is not. ``new_globs`` is ``accepted``
    minus the exact held strings; the overlap test below then drops a "new" directory that
    merely subsumes a held file the waiter had already asked for."""
    if accepted is None:
        return []
    new_globs = [g for g in accepted if g not in old_globs]
    if not new_globs:
        return []
    # Whether a waiter is blocked depends on the lease globs THIS update just wrote, so the
    # judgement needs the log as it is now: fold it again -- but only when some standing wait
    # asks for a file the widening took. Waits are recorded facts (the pre-update state holds
    # every one), so none overlapping the new globs means nobody can be overtaken and the
    # whole-log fold is skipped (B-update-add-globs-slow).
    standing = view.get().waiting.values()
    if not any(
        globs_overlap(g, x) for w in standing for x in (w.get("globs") or []) for g in new_globs
    ):
        return []
    view.drop()
    waiters = WG.waiters(view.get(), cfg, CLOCK.wall())
    blocked_before = {
        w.item for w in waiters if any(globs_overlap(g, x) for g in old_globs for x in w.globs)
    }
    return [
        {"item": w.item, "holder": w.holder, "globs": list(w.globs)}
        for w in waiters
        if w.item not in blocked_before
        and any(globs_overlap(g, x) for g in new_globs for x in w.globs)
    ]
