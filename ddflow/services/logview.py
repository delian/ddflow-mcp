"""The log folded OUTSIDE the append lock and brought up to date under it
(Block-replay-under-events-lock).

A check-then-act door must decide from every event there is at the moment it writes, and a
replay of the whole history takes seconds. Inside `log_view()` the first `view_state` reads and
folds the log; each later one applies only what was appended since (`infra.log._catchup`,
`core.model.extend`), so under the lock it costs a `stat` per shard. Whenever the change is not
provably an append that extends the held State, the log is read and folded whole again, under
the lock if that is where the caller stands: slower, never stale.

The held State is private to one scope (a `ContextVar`: no thread shares it). `view_state`
hands out the SAME object each time, brought forward in place with its leases put back as
folded: ask again after anything may have been appended, and do not keep the old answer to
compare with the new one.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..core.model import State, adopted_ids, extend, fold
from ..infra.log import EventLog
from ..infra.log._catchup import Cursor, appended, capture

#: The open scope's views, one per project root; None outside any scope.
_VIEWS: contextvars.ContextVar[dict[Path, _View] | None] = contextvars.ContextVar(
    "ddflow_log_views", default=None
)


class _View:
    """One read of a log, the State folded from it, and where each shard ended."""

    def __init__(self, log: EventLog) -> None:
        self.cursor: Cursor = capture(log.dir)
        self.events = log.read_all()
        self.seen = {e.id for e in self.events}
        self.adopted = adopted_ids(self.events)
        self.state: State | None = None
        #: (lease, its fields as folded) of the State handed out last
        self.as_folded: list[tuple[Any, dict[str, Any]]] = []

    def catch_up(self, log: EventLog) -> bool:
        """Take in what was appended since; False when this view cannot (rebuild it)."""
        got = appended(log.dir, self.cursor, self.seen)
        if got is None:
            return False
        tail, self.cursor = got
        if not tail:
            return True
        if self.events and tail[0].lamport <= self.events[-1].lamport:
            return False  # older than what is held (a merge brought it): the order changed
        self._restore()
        if self.state is not None:
            try:
                extend(self.state, tail, adopted=self.adopted)
            except ValueError:
                return False
        self.events = [*self.events, *tail]
        self.seen.update(e.id for e in tail)
        return True

    def hand_out(self) -> State:
        if self.state is None:
            self.state = fold(self.events, strict=False)
        else:
            self._restore()
        self.as_folded = [
            (it.lease, _copied(vars(it.lease))) for it in self.state.items.values() if it.lease
        ]
        return self.state

    def _restore(self) -> None:
        """Put every lease back as `fold` gave it: a caller re-times them for this clone
        (`localize`) and marks them on a throwaway basis (`expired_at`, while judging a
        break), and neither may reach the next hand-out."""
        for lease, fields in self.as_folded:
            vars(lease).clear()
            vars(lease).update(fields)
        self.as_folded = []


def _copied(fields: dict[str, Any]) -> dict[str, Any]:
    """``fields`` with their containers copied all the way down: an in-place edit is undone."""
    return {
        k: copy.deepcopy(v) if isinstance(v, (list, dict, set)) else v for k, v in fields.items()
    }


@contextlib.contextmanager
def log_view() -> Iterator[None]:
    """A scope in which the log is folded once and then followed; nested scopes share it."""
    if _VIEWS.get() is not None:
        yield
        return
    token = _VIEWS.set({})
    try:
        yield
    finally:
        _VIEWS.reset(token)


@contextlib.contextmanager
def transaction_state(log: EventLog) -> Iterator[State]:
    """`log.transaction()` with the state of the log as it is under the lock, folded before the
    lock was asked for: what a check-then-act door wants in place of a fold inside it."""
    with log_view():
        view_state(log)  # the whole read, before the lock
        with log.transaction():
            yield view_state(log)


def _current(log: EventLog) -> _View | None:
    views = _VIEWS.get()
    if views is None:
        return None
    key = Path(log.root)
    view = views.get(key)
    if view is None or not view.catch_up(log):
        view = views[key] = _View(log)
    return view


def view_state(log: EventLog) -> State:
    """The state of ``log`` as it is now (`fold`, not strict)."""
    view = _current(log)
    return fold(log.read_all(), strict=False) if view is None else view.hand_out()


def view_events(log: EventLog) -> list:
    """Every event of ``log`` as it is now, in a list of the caller's own."""
    view = _current(log)
    return log.read_all() if view is None else list(view.events)
