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
compare with the new one (copy the record you will compare against).
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from ..core.events import Event
from ..core.ids import taken
from ..core.model import State, adopted_ids, extend, fold, strict_refuses
from ..infra.log import EventLog
from ..infra.log._catchup import Cursor, appended, capture, prefix_digests, unchanged

T = TypeVar("T")

#: The open scope's views, one per project root; None outside any scope.
_VIEWS: contextvars.ContextVar[dict[Path, _View] | None] = contextvars.ContextVar(
    "ddflow_log_views", default=None
)


def _listed_at(directory: Path) -> tuple[int, int]:
    """When an entry of the folder was last added or removed; an append to one changes nothing."""
    try:
        st = directory.stat()
    except OSError:
        return (0, 0)
    return (st.st_mtime_ns, st.st_ctime_ns)


class _View:
    """One read of a log, the State folded from it, and where each shard ended."""

    def __init__(self, log: EventLog, *, kept: bool = False) -> None:
        self._read(log, kept)
        if kept and self.digests is None:  # written to meanwhile: again, now that the parse is warm
            self._read(log, kept)
        #: lines that read could not parse; `catch_up` refuses any later one
        self.skipped = log.skipped_lines
        self.seen = {e.id for e in self.events}
        self.adopted = adopted_ids(self.events)
        self.state: State | None = None
        #: (lease, its fields as folded) of the State handed out last
        self.as_folded: list[tuple[Any, dict[str, Any]]] = []

    def _read(self, log: EventLog, kept: bool) -> None:
        listed = _listed_at(log.dir)
        self.cursor: Cursor = capture(log.dir)
        #: of a view kept between commands: what it consumed of each shard, to be found unchanged;
        #: None when it is not to be kept
        self.digests = None
        if kept:
            with contextlib.suppress(FileNotFoundError):  # a shard went: the read leaves it out too
                self.digests = prefix_digests(log.dir, self.cursor)
        self.events = log.read_all()
        if self.digests is not None and not self._read_what_was_hashed(log, listed):
            self.digests = None  # good for this command only

    def catch_up(self, log: EventLog) -> bool:
        """Take in what was appended since; False when this view cannot (rebuild it)."""
        got = appended(log.dir, self.cursor, self.seen)
        if got is None or not self._prefixes_hold(log, got[1]):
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

    def _read_what_was_hashed(self, log: EventLog, listed: tuple[int, int]) -> bool:
        """Whether the whole read held no line but those the digests cover: nothing was written
        since the ends were noted, no shard ends in a line without its newline, and none came and
        went meanwhile (the folder is as it was ``listed``)."""
        return (
            capture(log.dir) == self.cursor
            and all(seen.end == seen.sig[0] for seen in self.cursor.values())
            and _listed_at(log.dir) == listed
        )

    def _prefixes_hold(self, log: EventLog, now: Cursor) -> bool:
        """Whether each shard that grew still begins with what a kept view consumed of it."""
        if self.digests is None:
            return True
        grew = {n: seen for n, seen in now.items() if self.cursor.get(n) != seen}
        old = {n: self.cursor[n] for n in grew if n in self.cursor}
        try:
            if any(self.digests[n] != d for n, d in prefix_digests(log.dir, old).items()):
                return False
            digests = prefix_digests(log.dir, grew)
            if not unchanged(log.dir, grew):
                return False  # written to since it was read: the hash may be of other bytes
            self.digests |= digests
        except OSError:
            return False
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


def in_log_view() -> bool:
    """Is a `log_view` scope open here? A reader inside one takes the view, not a fresh read."""
    return _VIEWS.get() is not None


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


class Resident:
    """The view of one project's log kept between the commands of a long-lived process
    (D-perf-index 4). `scope` is a `log_view` that starts from it. One command at a time has it:
    a second one, in another thread, gets a view of its own and waits for nobody."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._views: dict[Path, _View] = {}

    @contextlib.contextmanager
    def scope(self) -> Iterator[None]:
        if _VIEWS.get() is not None or not self._lock.acquire(blocking=False):
            with log_view():
                yield
            return
        views = _Kept(self._views)
        token = _VIEWS.set(views)
        try:
            yield
        except BaseException:
            views.clear()  # stopped half way: what it was doing to the State is not known
            raise
        finally:
            _VIEWS.reset(token)
            self._views = {root: v for root, v in views.items() if v.digests is not None}
            self._lock.release()


class _Kept(dict):
    """A scope's views that outlive it: made with the digests a long-kept view needs."""


def log_view_of(log: Any) -> contextlib.AbstractContextManager[None]:
    """`log_view` for a door whose log may be a stand-in (a narrow protocol): only an
    `EventLog` has shards to follow, anything else is read by its own `read_all`."""
    return log_view() if isinstance(log, EventLog) else contextlib.nullcontext()


@contextlib.contextmanager
def transaction_state(log: EventLog) -> Iterator[State]:
    """`log.transaction()` with the state of the log as it is under the lock, folded before the
    lock was asked for: what a check-then-act door wants in place of a fold inside it."""
    with log_view():
        view_state(log)  # the whole read, before the lock
        with log.transaction():
            yield view_state(log)


@contextlib.contextmanager
def screened_transaction(
    log: EventLog, screen: Callable[[State], T], bears_on: Callable[[Event, T], bool]
) -> Iterator[tuple[State, T]]:
    """`transaction_state` for a door whose check is too dear to run under the lock.

    ``screen(state)`` runs outside the lock. Under it, the events appended since are applied
    and, when none of them ``bears_on`` what ``screen`` answered, that answer stands. Else the
    lock is let go and the screen runs again, at most `[lease].fold_retries` times; the last
    try screens under the lock, so the write is always judged on the log it lands on (the
    rule of `EventLog.decide_then_append`). Yields (state as of now, the screen's answer);
    ``screen`` must be safe to run more than once."""
    with log_view():
        attempt = 0
        while True:
            state = view_state(log)
            view = _current(log)
            assert view is not None  # inside `log_view`
            count = len(view.events)
            judged = screen(state)
            with log.transaction():
                state = view_state(log)
                # a view rebuilt meanwhile says nothing about what is new: screen again
                if _current(log) is view and not any(
                    bears_on(e, judged) for e in view.events[count:]
                ):
                    yield state, judged
                    return
                if attempt >= log._fold_retry_budget():
                    yield state, screen(state)
                    return
            attempt += 1


def used_now(log: EventLog) -> Callable[[], dict[str, str]]:
    """Every id taken as of NOW (`core.ids.taken`), for `ids.confirm` under the log's lock:
    lazy, and inside `transaction_state` it reads only what was appended."""
    return lambda: taken(view_state(log), view_events(log))


def _current(log: EventLog) -> _View | None:
    views = _VIEWS.get()
    if views is None:
        return None
    key = Path(log.root)
    view = views.get(key)
    if view is None or not view.catch_up(log):
        view = views[key] = _View(log, kept=isinstance(views, _Kept))
    return view


def follow(log: EventLog, held: HeldLoad) -> None:
    """Let this scope's view of ``log`` start from a load made just before it was opened, when it
    has none yet; what was appended since is applied at the first question, as ever."""
    views = _VIEWS.get()
    if views is not None and Path(log.root) not in views and (view := held.take()) is not None:
        views[Path(log.root)] = view


class HeldLoad:
    """One read and fold of ``log`` that a later reader takes over (PP-identity-one-load): what
    was appended in between is applied to it, never a reason to load the log again. It is taken
    over ONCE, whoever still holds a reference: the taker changes the State it gets."""

    def __init__(self, log: EventLog) -> None:
        self._view: _View | None = _View(log)
        #: the state as first read: only for the one question asked before the take-over
        self.as_read = self._view.hand_out()

    def as_of_now(self, log: EventLog) -> tuple[list, State, int] | None:
        """(events, state, unparseable lines) of ``log`` as it is now; None when what changed is
        not provably an append to the held load, or it was taken already: the caller must then
        read the log whole."""
        view = self.take()
        if view is None or not view.catch_up(log):
            return None
        return list(view.events), view.hand_out(), view.skipped

    def take(self) -> _View | None:
        """The view itself, once."""
        view, self._view = self._view, None
        return view


def view_state(log: EventLog) -> State:
    """The state of ``log`` as it is now (`fold`, not strict)."""
    view = _current(log)
    return fold(log.read_all(), strict=False) if view is None else view.hand_out()


def view_events(log: EventLog) -> list:
    """Every event of ``log`` as it is now, in a list of the caller's own."""
    view = _current(log)
    return log.read_all() if view is None else list(view.events)


def strict_view(log: EventLog) -> tuple[State, list]:
    """(state, events) as of now for a reader that must not guess: ValueError when the log
    holds what this ddflow cannot read (a damaged line, or anything a strict `fold` raises
    on: `strict_refuses` reads that off a non-strict State, so a held one is used as it is
    unless the answer is a refusal)."""
    view = _current(log)
    if view is None:
        events = log.read_all()
        skipped = log.skipped_lines
    else:
        events, skipped = list(view.events), view.skipped
    if skipped:
        raise ValueError(f"{skipped} unparseable line(s)")
    state = None if view is None else view.hand_out()
    if state is None or strict_refuses(state):
        state = fold(events, strict=True)  # raises with the strict reader's words
    return state, events
