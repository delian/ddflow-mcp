"""The bound on how long ONE call may wait for the append lock (fix-B-lane-mcp-busy-bound).

An MCP client gives a call tens of seconds; the log's own waits are longer (30 s for a lease,
180 s for a gate record), so a call made while the lock was held outlived its client, which then
knew neither what happened nor whether to repeat it. Inside `bounded_wait(s)` the waits for the
append lock add up to at most ``s`` seconds and then fail as BUSY: who holds the lock, when to
retry, and that nothing was written.

* The bound is the CALL's, not each wait's: a write that folds and tries again spends one budget.
* It caps every wait, an explicit one too. It is therefore only for verbs whose first effect is
  their append, never for one that records finished work (a gate that ran, a landing).
* A lock ONE holder keeps is seen before the verb reads the log (`_lock.busy_if_stuck`), so the
  answer does not also cost a fold, which on a large log takes longer than the bound. A lock
  taken while the verb reads is still met at the append, with what is left of the bound.
* Once the call has written an event the bound is off: the rest must not be abandoned half way,
  and "busy, nothing was written" would be false. `answered()` puts it back for what only
  follows the answer (wave stamping, notes), which is best effort.

Layer `infra.log`; no I/O and no port of its own. The bound is a `ContextVar`, so one server call
never bounds another, and code outside a bound behaves exactly as before."""

from __future__ import annotations

import contextlib
import math
from collections.abc import Iterator
from contextvars import ContextVar


class Bound:
    """What is left of one call's wait, and whether the call has written an event."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.left = seconds
        self.wrote = False
        self.answered = False

    @property
    def active(self) -> bool:
        """Is the next wait capped?"""
        return self.answered or not self.wrote

    @property
    def busy(self) -> bool:
        """Would a timeout now mean "nothing was written, repeat the call"?"""
        return not self.wrote

    def cap(self, wait_s: float) -> float:
        return min(wait_s, self.left) if self.active else wait_s

    def spend(self, waited_s: float) -> None:
        if self.active:
            self.left = max(0.0, self.left - waited_s)

    def retry_in_s(self, waiting: int) -> int:
        """When to try again: longer behind a longer line, never past the bound itself."""
        return max(1, min(1 + waiting, math.ceil(self.seconds)))


_BOUND: ContextVar[Bound | None] = ContextVar("ddflow_append_lock_bound", default=None)


def current() -> Bound | None:
    """The bound of the running call, or None."""
    return _BOUND.get()


@contextlib.contextmanager
def bounded_wait(seconds: float) -> Iterator[Bound | None]:
    """Cap the append-lock waits made inside at ``seconds`` in total; 0 or less caps nothing."""
    if seconds <= 0:
        yield None
        return
    bound = Bound(seconds)
    token = _BOUND.set(bound)
    try:
        yield bound
    finally:
        _BOUND.reset(token)


def note_written() -> None:
    """An event of this call is on disk."""
    if (bound := _BOUND.get()) is not None:
        bound.wrote = True


def answered() -> None:
    """The call's result is in hand: what still waits for the lock only delays it."""
    if (bound := _BOUND.get()) is not None:
        bound.answered = True
