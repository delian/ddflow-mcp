"""The host pressure level for the current config (RES-pressure-level).

One reading (`HostResources.read`, built on the shared host signals) and one function
(`core.resources.pressure`) decide the level; this module only turns config into `Marks`.
The cpu marks default to the governor's own `[schedule.signals.load_per_core]` low/high, so
there is no second set of cpu thresholds and no second load sampling.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from ..config_sections.schedule import SHIPPED_MARKS
from ..core.resources import Marks


def _ordered(
    busy: float, over: float, higher_worse: bool, *, over_set: bool
) -> tuple[float, float]:
    """The pair with busy no later than overloaded. In an inverted pair the mark somebody set stays and
    the default moves to it (B2e1c21be43: a set overloaded mark was put off by a busy default); with
    both set, the stricter one, overloaded, stays."""
    if (busy > over) if higher_worse else (busy < over):
        return (over, over) if over_set else (busy, busy)
    return busy, over


def marks_of(cfg: Any) -> Marks:
    """The marks of a loaded `Config`: a knob is set when any layer gave it, the default's value or not."""
    given = {
        k for k in section_of(cfg) if cfg.sources.get(f"resources.{k}", "default") != "default"
    }
    return marks_from(cfg.schedule.signals, section_of(cfg), given)


def marks_from(
    signals: Mapping[str, Any], section: Mapping[str, float], given: Collection[str] = ()
) -> Marks:
    """`signals` is `[schedule.signals]`, `section` the `[resources]` values (knob name -> value),
    ``given`` the names of those somebody set."""
    gov = (
        signals.get("load_per_core") or SHIPPED_MARKS["load_per_core"]
    )  # one source: the governor's
    low = float(gov.get("low", SHIPPED_MARKS["load_per_core"]["low"]))
    high = float(gov.get("high", SHIPPED_MARKS["load_per_core"]["high"]))
    cpu_busy = float(section["cpu_busy_pct"]) or low * 100.0
    cpu_over = float(section["cpu_overloaded_pct"]) or high * 100.0

    def pair(stem: str, higher: bool) -> tuple[float, float]:
        name = f"{stem}_overloaded_pct"
        busy, over = float(section[f"{stem}_busy_pct"]), float(section[name])
        return _ordered(busy, over, higher, over_set=name in given)

    return Marks(
        cpu=_ordered(cpu_busy, cpu_over, True, over_set=bool(section["cpu_overloaded_pct"])),
        psi=pair("psi", True),
        mem_available=pair("mem_available", False),
        disk=pair("disk", True),
        inode=pair("inode", True),
        pids=pair("pids", True),
        fd=pair("fd", True),
    )


def section_of(cfg: Any) -> dict[str, float]:
    """The `[resources]` values of a loaded `Config` (each knob read by its own name)."""
    r = cfg.resources
    return {
        "cpu_busy_pct": r.cpu_busy_pct,
        "cpu_overloaded_pct": r.cpu_overloaded_pct,
        "psi_busy_pct": r.psi_busy_pct,
        "psi_overloaded_pct": r.psi_overloaded_pct,
        "mem_available_busy_pct": r.mem_available_busy_pct,
        "mem_available_overloaded_pct": r.mem_available_overloaded_pct,
        "disk_busy_pct": r.disk_busy_pct,
        "disk_overloaded_pct": r.disk_overloaded_pct,
        "inode_busy_pct": r.inode_busy_pct,
        "inode_overloaded_pct": r.inode_overloaded_pct,
        "pids_busy_pct": r.pids_busy_pct,
        "pids_overloaded_pct": r.pids_overloaded_pct,
        "fd_busy_pct": r.fd_busy_pct,
        "fd_overloaded_pct": r.fd_overloaded_pct,
    }
