"""`FakeScopeControl`: records the scopes it was asked to stop and stops nothing real."""

from __future__ import annotations

from ..scopecontrol import ScopeControl, ours
from . import fake


@fake
class FakeScopeControl(ScopeControl):
    def __init__(self, *, accepts: bool = True) -> None:
        self.stopped: list[str] = []
        self.accepts = accepts

    def stop(self, unit: str) -> bool:
        if not ours(unit):
            return False
        self.stopped.append(unit)
        return self.accepts
