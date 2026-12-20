"""The one-line text of a host-resources reading (the value and port: `adapters/host_resources`)."""

from __future__ import annotations

from ..adapters.host_resources import FIELDS, Resources

__all__ = ["FIELDS", "Resources", "line"]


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
