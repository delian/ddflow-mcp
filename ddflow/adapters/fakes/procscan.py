"""`FakeProcTable`: an in-memory `ProcTable`. The processes are the ones it is given."""

from __future__ import annotations

from collections.abc import Iterable

from ..procscan import ProcInfo
from . import fake


@fake
class FakeProcTable:
    """Nothing reads the host; ``available=False`` models a host with no process table."""

    def __init__(
        self, procs: Iterable[ProcInfo] = (), *, uid: int = 1000, available: bool = True
    ) -> None:
        self._procs = sorted(procs, key=lambda p: p.pid)
        self._uid = uid
        self._available = available

    def available(self) -> bool:
        return self._available

    def own_uid(self) -> int:
        return self._uid

    def snapshot(self) -> list[ProcInfo]:
        return list(self._procs) if self._available else []
