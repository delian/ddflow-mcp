"""The `Poller` port: wait until one of several sources can be read or written (RS-pty-ports).

A supervisor serves a pty, a listener and a handful of clients from one loop that sleeps until
something is ready. Waiting is an operating-system call (`select`), so it sits behind a port like
every other one: the loop asks a `Poller` and the adapter says which registered sources are ready.
The default adapter `OsPoller` wraps `selectors`; the shipped fake (`FakePoller`) asks each source
for its readiness, so a supervisor wired to fake sources runs one step at a time with no real
descriptor, no clock and no waiting.

A source is anything with a ``fileno()`` (a real descriptor for the OS adapter); the sources the
other ports hand out (`PtySession`, `Stream`, `Listener`, `Terminal`) all qualify. The ``tag`` given
at registration comes back with each ready event, so the loop never maps descriptors to objects.

Home: `ddflow.adapters.poller` (`OsPoller`); fake `FakePoller` in `ddflow/adapters/fakes/poller.py`.
"""

from __future__ import annotations

import selectors
from typing import Any, Protocol, runtime_checkable

from .ports import port

#: Readiness a source is registered for, and that `wait` reports: a bit set (READ | WRITE).
READ = selectors.EVENT_READ
WRITE = selectors.EVENT_WRITE


@runtime_checkable
class Source(Protocol):
    """Something a `Poller` can wait on: it names a descriptor. Not a port: a handle type."""

    def fileno(self) -> int:
        """The descriptor a real poller waits on (a fake source answers any integer)."""


@port
@runtime_checkable
class Poller(Protocol):
    """Wait for readiness on registered sources. Home: `ddflow.adapters.poller` (`OsPoller`)."""

    def register(self, source: Source, events: int, tag: Any) -> None:
        """Start waiting on ``source`` for ``events`` (READ, WRITE or both); ``tag`` comes back."""

    def modify(self, source: Source, events: int, tag: Any) -> None:
        """Change what a registered source is waited for; KeyError when it is not registered."""

    def unregister(self, source: Source) -> None:
        """Stop waiting on ``source``; KeyError when it is not registered."""

    def wait(self, timeout: float) -> list[tuple[Any, int]]:
        """Sleep at most ``timeout`` seconds; the (tag, ready events) of each ready source."""

    def close(self) -> None:
        """Release the poller; no source is closed."""


class OsPoller:
    """`Poller` over `selectors` (epoll, kqueue or poll, whichever the platform has)."""

    def __init__(self) -> None:
        self._sel = selectors.DefaultSelector()

    def register(self, source: Source, events: int, tag: Any) -> None:
        self._sel.register(source, events, tag)

    def modify(self, source: Source, events: int, tag: Any) -> None:
        self._sel.modify(source, events, tag)

    def unregister(self, source: Source) -> None:
        self._sel.unregister(source)

    def wait(self, timeout: float) -> list[tuple[Any, int]]:
        return [(key.data, mask) for key, mask in self._sel.select(timeout=max(0.0, timeout))]

    def close(self) -> None:
        self._sel.close()
