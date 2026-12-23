"""`FakeContainment`: a host with the tiers it is told it has; it probes nothing real."""

from __future__ import annotations

from ..contain import Containment, Facts
from . import fake


@fake
class FakeContainment(Containment):
    def __init__(self, facts: Facts | None = None) -> None:
        self.have = facts or Facts(process_group=True)
        self.probes = 0

    def facts(self) -> Facts:
        self.probes += 1
        return self.have
