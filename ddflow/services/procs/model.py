"""The ledger's vocabulary: what is recorded about a process ddflow started.

A ledger entry is keyed by the machine life and the process life: ``boot_id + pid + start``
(the kernel's start time), never the pid alone, because a pid is reused. The three lifetime
classes say what an owner's death means for the process (R-process-containment-tiers).
"""

from __future__ import annotations

from dataclasses import dataclass

from ...adapters.digest import content_digest

#: Ends with its owner: a gate, a suite, a lane's child. An orphan once the owner is gone.
EPHEMERAL = "ephemeral"
#: Outlives its owner on purpose (a detached job); reaped only when it exceeds `max_age_s`.
DURABLE = "durable"
#: Serves several owners (a companion daemon); never reaped on one owner's death, only by age.
SHARED_DAEMON = "shared-daemon"
LIFETIMES = (EPHEMERAL, DURABLE, SHARED_DAEMON)

RUNNING = "running"
ENDED = "ended"
REAPED = "reaped"


def identity(boot_id: str, pid: int, start: str) -> str:
    """The ledger id of one process life: ``PR-`` and twelve hex digits of boot id, pid, start."""
    return "PR-" + content_digest(f"{boot_id}\0{pid}\0{start}")[:12]


@dataclass(frozen=True)
class Entry:
    """One process ddflow started, as the log has it."""

    id: str
    boot_id: str
    pid: int
    start: str
    argv: tuple[str, ...]  # for display: clipped, and redacted in the log
    argv_digest: str  # of the whole unredacted command line: what a live process is compared by
    pgid: int
    group: bool  # the process leads a group ddflow made for it: a group signal may be used
    cwd: str
    kind: str  # what started it: lane, gate, ci, companion, pty, ...
    lifetime: str
    owner: str  # the lane, session or item that owns it
    owner_pid: int  # 0 when there is no owning process to watch
    owner_start: str
    item: str
    unit: str  # the scope unit it runs in, if any
    epoch: int
    started_at: float
    state: str = RUNNING
    reason: str = ""
    ended_at: float = 0.0
