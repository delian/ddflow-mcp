"""The shipped fake of the `Poller` port: readiness comes from the sources, nothing waits.

A fake source (a `FakeStream`, `FakePtySession` ...) has ``ready() -> int`` giving the READ and
WRITE bits it is ready for now. `FakePoller.wait` returns the registered sources that are ready for
something they were registered for, in registration order, and advances the injected clock by
``timeout`` when none is (so a timer-driven loop makes progress with no real time). A source with
no ``ready`` method is never ready: it cannot be waited on by a fake.
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock
from ..poller import Poller, Source
from . import fake


@fake
class FakePoller(Poller):
    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock
        self._items: dict[int, tuple[Source, int, Any]] = {}
        self.closed = False
        self.waits: list[float] = []  #: the timeout of every `wait`, in order

    def register(self, source: Source, events: int, tag: Any) -> None:
        if id(source) in self._items:
            raise KeyError(f"{source!r} is already registered")
        self._items[id(source)] = (source, events, tag)

    def modify(self, source: Source, events: int, tag: Any) -> None:
        if id(source) not in self._items:
            raise KeyError(f"{source!r} is not registered")
        self._items[id(source)] = (source, events, tag)

    def unregister(self, source: Source) -> None:
        if self._items.pop(id(source), None) is None:
            raise KeyError(f"{source!r} is not registered")

    def wait(self, timeout: float) -> list[tuple[Any, int]]:
        self.waits.append(timeout)
        ready: list[tuple[Any, int]] = []
        for source, events, tag in list(self._items.values()):
            now = getattr(source, "ready", lambda: 0)() & events
            if now:
                ready.append((tag, now))
        if not ready and self.clock is not None:
            self.clock.sleep(max(0.0, timeout))
        return ready

    def close(self) -> None:
        self.closed = True
        self._items.clear()
