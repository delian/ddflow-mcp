"""`FakeProcControl`: a scripted process table that signals nothing real.

It holds the processes it is given, records every signal in `signals`, and by default a
signalled process ends (``dies_on`` names which signals end one: a process in ``stubborn``
ignores SIGTERM, as a daemon that handles it would). Nothing here can reach a real process.
"""

from __future__ import annotations

import signal as _signal

from ..proccontrol import ProcControl, ProcState
from . import fake


@fake
class FakeProcControl(ProcControl):
    def __init__(
        self,
        processes: list[ProcState] | None = None,
        *,
        boot: str = "boot-1",
        own: int = 4242,
        own_group: int = 4242,
        stubborn: set[int] | None = None,
    ) -> None:
        self.table: dict[int, ProcState] = {p.pid: p for p in processes or []}
        self.boot = boot
        self.own = own
        self.own_group = own_group
        self.stubborn: set[int] = set(stubborn or ())
        self.signals: list[tuple[int, int, bool]] = []

    def boot_id(self) -> str:
        return self.boot

    def inspect(self, pid: int) -> ProcState | None:
        return self.table.get(pid)

    def signal(self, pid: int, sig: int, *, group: bool = False) -> bool:
        self.signals.append((pid, sig, group))
        victims = [p for p in self.table.values() if group and p.pgid == pid] or (
            [self.table[pid]] if pid in self.table else []
        )
        if not victims:
            return False
        for p in victims:
            if sig == _signal.SIGKILL or (sig == _signal.SIGTERM and p.pid not in self.stubborn):
                self.table.pop(p.pid, None)
        return True

    def own_pid(self) -> int:
        return self.own

    def own_pgid(self) -> int:
        return self.own_group
