"""`FakeRefusalStore`: refusals in memory (the fake of the `RefusalStore` port)."""

from __future__ import annotations

from ddflow.adapters.refusal_store import Kept, Refusal

from . import fake


@fake
class FakeRefusalStore:
    """Starts as a machine that never kept any. ``now`` is the time `begin` notes."""

    def __init__(self, *rows: Refusal, now: str = "2026-01-01T00:00:00Z") -> None:
        self.now, self.kept = now, None if not rows else Kept(rows[0].at, tuple(rows))

    def begin(self) -> None:
        self.kept = self.kept or Kept(self.now, ())

    def add(self, refusal: Refusal) -> None:
        since, rows = (self.kept.since, self.kept.rows) if self.kept else (refusal.at, ())
        self.kept = Kept(since, (*rows, refusal))

    def read(self) -> Kept | None:
        return self.kept


__all__ = ["FakeRefusalStore"]
