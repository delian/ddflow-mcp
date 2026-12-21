"""The host pressure level for the current config (RES-pressure-level).

One reading (`HostResources.read`, built on the shared host signals) and one function
(`core.resources.pressure`) decide the level; this module only turns config into `Marks`.
The cpu marks default to the governor's own `[schedule.signals.load_per_core]` low/high, so
there is no second set of cpu thresholds and no second load sampling.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..core.resources import Marks

#: The governor's shipped marks, used when `[schedule.signals.load_per_core]` is not set.
_GOVERNOR_FALLBACK = {"low": 0.15, "high": 0.75}


def _ordered(busy: float, over: float, higher_worse: bool) -> tuple[float, float]:
    """A mistyped pair never inverts the band: overloaded is at least as bad as busy."""
    return (busy, max(busy, over)) if higher_worse else (busy, min(busy, over))


def marks_from(signals: Mapping[str, Any], section: Mapping[str, float]) -> Marks:
    """`signals` is `[schedule.signals]`, `section` the `[resources]` values (knob name -> value)."""
    gov = signals.get("load_per_core") or {}
    low = float(gov.get("low", _GOVERNOR_FALLBACK["low"]))
    high = float(gov.get("high", _GOVERNOR_FALLBACK["high"]))
    cpu_busy = float(section["cpu_busy_pct"]) or low * 100.0
    cpu_over = float(section["cpu_overloaded_pct"]) or high * 100.0

    def pair(stem: str, higher: bool) -> tuple[float, float]:
        return _ordered(
            float(section[f"{stem}_busy_pct"]), float(section[f"{stem}_overloaded_pct"]), higher
        )

    return Marks(
        cpu=_ordered(cpu_busy, cpu_over, True),
        psi=pair("psi", True),
        mem_available=pair("mem_available", False),
        disk=pair("disk", True),
        inode=pair("inode", True),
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
    }
