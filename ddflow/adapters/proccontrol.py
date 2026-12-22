"""The `ProcControl` port: inspect one process by its identity and signal it (PROC-ledger-reaper).

The process ledger (`ddflow.services.procs`) records processes ddflow started and later stops
the orphaned ones. Both need the same few facts about a process and nothing more: the machine
life (boot id), the pid, the kernel start time (a recycled pid has another start), the argv and
the process group. This port is the ONE place that reads them and the ONE place that signals,
so the service decides from plain data and a test drives it with `FakeProcControl`, never a
real kill.

Linux reads `/proc`; a host without it answers `inspect` with None for every pid, which the
service reads as "cannot confirm", never as "safe to signal". Nothing here picks WHICH process
to stop: that is the ledger's job.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import proc as P
from .ports import port

_BOOT_ID = "/proc/sys/kernel/random/boot_id"
_PGRP_AT = 2  #: the process group's index among the stat fields after the command name
_PPID_AT = 1


@dataclass(frozen=True)
class ProcState:
    """One live process as the kernel shows it: the identity pair is ``(pid, start)``."""

    pid: int
    start: str
    argv: tuple[str, ...]
    pgid: int
    ppid: int


@port
@runtime_checkable
class ProcControl(Protocol):
    """Read one process's identity and signal it. Home: `ddflow.adapters.proccontrol`
    (`SystemProcControl`); fake `FakeProcControl`. Single adapter; a second is a bug."""

    def boot_id(self) -> str:
        """The kernel's boot id ('' when unreadable): another value means the machine restarted."""

    def inspect(self, pid: int) -> ProcState | None:
        """The live process ``pid`` (a zombie is not live), or None when there is none or it
        cannot be read."""

    def signal(self, pid: int, sig: int, *, group: bool = False) -> bool:
        """Send ``sig`` to ``pid``, or to its whole group with ``group``. True when delivered;
        False when the process is gone or not ours. Never raises."""

    def own_pid(self) -> int:
        """This process's id: the one a caller must never signal."""

    def own_pgid(self) -> int:
        """This process's group id: a group signal must never reach it."""


class SystemProcControl:
    """The default adapter: `/proc` and the OS signal call. Stateless."""

    def boot_id(self) -> str:
        try:
            return Path(_BOOT_ID).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def inspect(self, pid: int) -> ProcState | None:
        if not isinstance(pid, int) or pid <= 0 or not P.alive(pid):
            return None
        parts = P._process_stat_parts(pid)
        if parts is None:
            return None
        fields = parts[1]
        try:
            ppid, pgid, start = int(fields[_PPID_AT]), int(fields[_PGRP_AT]), fields[19]
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (IndexError, ValueError, OSError):
            return None
        argv = tuple(a.decode("utf-8", "surrogateescape") for a in raw.split(b"\0") if a)
        return ProcState(pid, start, argv, pgid, ppid)

    def signal(self, pid: int, sig: int, *, group: bool = False) -> bool:
        if not isinstance(pid, int) or pid <= 1:
            return False
        return P.signal_pid(pid, sig, group=group)

    def own_pid(self) -> int:
        return P.current_pid()

    def own_pgid(self) -> int:
        parts = P._process_stat_parts(P.current_pid())
        try:
            return int(parts[1][_PGRP_AT]) if parts else 0
        except (IndexError, ValueError):
            return 0


#: The one stateless instance callers default to; a test passes `FakeProcControl` instead.
DEFAULT = SystemProcControl()
