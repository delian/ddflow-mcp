"""One normalised picture of host capacity: the ResourceProbe port.

Every figure is a ``float`` percentage or ``None``. ``None`` means UNKNOWN (the platform
or a reader could not supply it) and is never ``0``: a zero would read as "perfectly
healthy" and move a decision on no evidence. ``reasons`` names why each unknown field is
unknown. Adapters live in ``infra/hostprobe.py``; :class:`FakeProbe` serves tests.

=================== ===================================================================
field               meaning
=================== ===================================================================
``cpu_pct``         one-minute load / effective cores * 100 (cgroup quota aware)
``cpu_cores``       effective cores that figure was divided by
``psi_cpu/io/mem``  PSI ``some avg10`` (percent of time stalled); None without PSI
``mem_available_pct`` available / total memory, clamped by the cgroup memory limit
``disk_used_pct``   worst used-space percent over the repo, worktree and temp filesystems
``inode_used_pct``  worst used-inode percent over the same filesystems
``pids_used_pct``   cgroup pids.current / pids.max; None when unlimited
``fd_used_pct``     open file descriptors / soft RLIMIT_NOFILE
=================== ===================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Protocol, runtime_checkable

FIELDS = (
    "cpu_pct",
    "cpu_cores",
    "psi_cpu",
    "psi_io",
    "psi_mem",
    "mem_available_pct",
    "disk_used_pct",
    "inode_used_pct",
    "pids_used_pct",
    "fd_used_pct",
)


@dataclass(frozen=True)
class Resources:
    cpu_pct: float | None = None
    cpu_cores: float | None = None
    psi_cpu: float | None = None
    psi_io: float | None = None
    psi_mem: float | None = None
    mem_available_pct: float | None = None
    disk_used_pct: float | None = None
    inode_used_pct: float | None = None
    pids_used_pct: float | None = None
    fd_used_pct: float | None = None
    #: per-filesystem detail: role -> {"disk_used_pct", "inode_used_pct"} (deduped by device)
    filesystems: dict[str, dict[str, float | None]] = field(default_factory=dict)
    #: field name -> one-line cause, for each unknown field
    reasons: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """The one wire payload shared by the CLI (``--json``) and the MCP tool."""
        out: dict[str, object] = {f.name: getattr(self, f.name) for f in fields(self)}
        out["filesystems"] = {k: dict(v) for k, v in self.filesystems.items()}
        out["reasons"] = dict(self.reasons)
        return out


@runtime_checkable
class ResourceProbe(Protocol):
    def read(self) -> Resources: ...


class FakeProbe:
    """Scripted probe: returns the next :class:`Resources`, the last repeating."""

    def __init__(self, *script: Resources) -> None:
        self.script = list(script) or [Resources()]
        self.calls = 0

    def read(self) -> Resources:
        r = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        return r


def _n(v: float | None, unit: str = "%") -> str:
    return "?" if v is None else f"{v:g}{unit}"


def line(r: Resources) -> str:
    """One plain line of every known figure; an unknown one prints ``?`` (never 0)."""
    return (
        f"cpu {_n(r.cpu_pct)}/{_n(r.cpu_cores, 'c')} mem-free {_n(r.mem_available_pct)} "
        f"psi {_n(r.psi_cpu, '')}/{_n(r.psi_io, '')}/{_n(r.psi_mem, '')} "
        f"disk {_n(r.disk_used_pct)} inode {_n(r.inode_used_pct)} "
        f"pids {_n(r.pids_used_pct)} fd {_n(r.fd_used_pct)}"
    )
