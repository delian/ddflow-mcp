"""The shim's limits: fallbacks, ceilings and the clamp of what a snapshot says (SU-shim).

The real values are the `[mcp]` knobs (`shim_*`, `init_snapshot_max_age_s`) the worker writes
into the snapshot's `limits`; `DEFAULTS` are only the fallback before one exists. A value that is
not a finite number in range falls back to its default, and one above its ceiling is cut to it,
so a hostile or broken snapshot cannot make the shim wait forever or allocate without bound.
Stdlib only.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from . import snapshot as S

#: Fallbacks before a snapshot carries the `[mcp]` knobs (shim_* and init_snapshot_max_age_s).
DEFAULTS = {
    "restart_max": 3,
    "restart_window_s": 60.0,
    "hello_timeout_s": 30.0,
    "drain_timeout_s": 30.0,
    "max_line_bytes": 16 * 1024 * 1024,
    "init_max_age_s": 300.0,
}
CEILINGS = {
    "restart_max": 20,
    "restart_window_s": 3600.0,
    "hello_timeout_s": 300.0,
    "drain_timeout_s": 600.0,
    "max_line_bytes": 64 * 1024 * 1024,
    "init_max_age_s": 7 * 86400.0,
}
_FLOORS = {"restart_max": 0, "max_line_bytes": 1024, "init_max_age_s": 0}  # the rest: above 0


def clamp(raw: Any) -> dict[str, Any]:
    """The usable entries of a `limits` object: a number in range, clamped to its ceiling."""
    out: dict[str, Any] = {}
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        if key not in DEFAULTS or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if (
            not math.isfinite(value)
            or value < _FLOORS.get(key, 0)
            or (value == 0 and key not in _FLOORS)
        ):
            continue
        capped = min(value, CEILINGS[key])
        out[key] = int(capped) if isinstance(DEFAULTS[key], int) else float(capped)
    return out


def limits_for(repo: Path) -> dict[str, Any]:
    data = S.read(repo)
    return {**DEFAULTS, **clamp(data.get("limits") if data else None)}
