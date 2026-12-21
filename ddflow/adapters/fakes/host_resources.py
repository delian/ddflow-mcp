"""`FakeHostResources`: scripted host readings (the fake of the `HostResources` port)."""

from __future__ import annotations

from ddflow.adapters.host_resources import Resources

from . import fake


@fake
class FakeHostResources:
    """Returns the next scripted :class:`Resources`; the last one repeats. No script is an
    all-unknown reading (every field None), never zeros."""

    def __init__(self, *script: Resources) -> None:
        self.script = list(script) or [Resources()]
        self.calls = 0

    def read(self) -> Resources:
        r = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        return r


__all__ = ["FakeHostResources"]
