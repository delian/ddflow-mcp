"""The one-line text of a host-resources reading (the value and port: `adapters/host_resources`)."""

from __future__ import annotations

from dataclasses import dataclass

from ..adapters.host_resources import FIELDS, Resources

__all__ = ["FIELDS", "LEVELS", "Marks", "Pressure", "Resources", "compact", "line", "pressure"]

#: Worst last. An unknown figure never raises the level (neutral, as in the flow controller).
LEVELS = ("ok", "busy", "overloaded")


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


@dataclass(frozen=True)
class Marks:
    """``(busy, overloaded)`` per signal. cpu, psi, disk and inode are percentages where
    HIGHER is worse (the level is reached AT the mark); ``mem_available`` is the free share
    where LOWER is worse (reached at or under the mark)."""

    cpu: tuple[float, float]
    psi: tuple[float, float]
    mem_available: tuple[float, float]
    disk: tuple[float, float]
    inode: tuple[float, float]
    pids: tuple[float, float]
    fd: tuple[float, float]


@dataclass(frozen=True)
class Pressure:
    """One level for the whole host, the signal that drove it and what an agent should do."""

    level: str
    signal: str = ""
    value: float | None = None
    hint: str = ""
    #: how many of the judged figures were unknown (they never raise the level)
    unknown: int = 0


#: signal field -> (label, where the marks live, higher is worse, what an agent should do)
_SIGNALS: tuple[tuple[str, str, str, bool, str], ...] = (
    ("cpu_pct", "cpu", "cpu", True, "defer full test runs and heavy parallel work"),
    ("psi_cpu", "psi", "cpu stall", True, "defer full test runs"),
    ("psi_io", "psi", "io stall", True, "defer full test runs and large writes"),
    ("psi_mem", "psi", "memory stall", True, "defer memory-heavy runs"),
    ("mem_available_pct", "mem_available", "memory free", False, "avoid memory-heavy runs"),
    ("disk_used_pct", "disk", "disk", True, "run ddflow cleanup"),
    ("inode_used_pct", "inode", "inodes", True, "run ddflow cleanup"),
    ("pids_used_pct", "pids", "pids", True, "stop idle agents or processes before starting more"),
    ("fd_used_pct", "fd", "file descriptors", True, "close idle sessions before opening more"),
)


def _reached(value: float, marks: tuple[float, float], higher_worse: bool) -> int:
    """0 ok, 1 busy, 2 overloaded."""
    busy, over = marks
    if higher_worse:
        return 2 if value >= over else 1 if value >= busy else 0
    return 2 if value <= over else 1 if value <= busy else 0


def pressure(r: Resources, marks: Marks) -> Pressure:
    """The worst signal decides; ties keep the first in table order. Unknown never counts."""
    worst, best = 0, None
    unknown = 0
    for field, group, label, higher, action in _SIGNALS:
        value = getattr(r, field)
        if value is None:
            unknown += 1
            continue
        rank = _reached(value, getattr(marks, group), higher)
        if rank > worst:
            worst = rank
            what = "full" if field == "disk_used_pct" else "used" if higher else ""
            best = (field, value, f"{label} {value:g}%{' ' + what if what else ''}: {action}")
    if best is None:
        return Pressure("ok", unknown=unknown)
    return Pressure(LEVELS[worst], best[0], best[1], best[2], unknown)


def compact(r: Resources, p: Pressure) -> str:
    """One token-lean line for a status surface: ``host: ok cpu 41% io 3% mem 62% free disk
    71% (repo) inodes 12%``. An unknown figure is left out (never printed as 0); a level that is
    not ok leads with its hint, which names the signal that drove it. Nothing known gives
    ``host: unknown``."""
    parts = []
    for label, value, suffix in (
        ("cpu", r.cpu_pct, ""),
        ("io", r.psi_io, ""),
        ("mem", r.mem_available_pct, " free"),
        ("disk", r.disk_used_pct, " (repo)"),
        ("inodes", r.inode_used_pct, ""),
    ):
        if value is not None:
            parts.append(f"{label} {value:.0f}%{suffix}")
    if not parts and p.level == "ok":
        return "host: unknown"
    head = f"host: {p.level}" + (f" ({p.hint})" if p.level != "ok" and p.hint else "")
    return f"{head} {' '.join(parts)}".rstrip()
