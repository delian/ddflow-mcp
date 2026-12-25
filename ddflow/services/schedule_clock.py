"""The clock of a what-if tick (`ddflow schedule tick --now`): a given instant, real durations."""

from __future__ import annotations

from datetime import UTC, datetime

from ..adapters.clock import Clock


class AtClock:
    """A Clock whose wall time is a given instant (`ddflow schedule tick --now`, a what-would-fire
    question); monotonic time and sleeping are the base clock's."""

    def __init__(self, base: Clock, wall: float) -> None:
        self._base, self._wall = base, float(wall)

    def wall(self) -> float:
        return self._wall

    def wall_ns(self) -> int:
        return round(self._wall * 1_000_000_000)

    def monotonic(self) -> float:
        return self._base.monotonic()

    def now_utc(self) -> datetime:
        return datetime.fromtimestamp(self._wall, UTC)

    def sleep(self, seconds: float) -> None:
        self._base.sleep(seconds)
