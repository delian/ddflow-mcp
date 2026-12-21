"""One normalised picture of host capacity: the `HostResources` port and its `Resources` value.

Every figure is a ``float`` percentage or ``None``. ``None`` means UNKNOWN (the platform
or a reader could not supply it) and is never ``0``: a zero would read as "perfectly
healthy" and move a decision on no evidence. ``reasons`` names why each unknown field is
unknown. The port, its value type and its fake live in ``ddflow/adapters``; the default adapter is ``infra/hostprobe.py``.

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

from .ports import port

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


@port
@runtime_checkable
class HostResources(Protocol):
    """One read of this host's capacity. Default adapter: `ddflow.infra.hostprobe.HostProbe`
    (Linux, cgroup v2 aware); fake `FakeHostResources`. Home: `ddflow.adapters.host_resources`."""

    def read(self) -> Resources: ...
