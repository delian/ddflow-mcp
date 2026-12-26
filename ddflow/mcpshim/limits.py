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

#: The `hard_restart` limit: `[mcp].shim_hard_restart` off, on_upgrade, auto.
RESTART_OFF, RESTART_ON_UPGRADE, RESTART_AUTO = 0, 1, 2
#: Fallbacks before a snapshot carries the `[mcp]` knobs (shim_* and init_snapshot_max_age_s).
DEFAULTS = {
    "restart_max": 3,
    "restart_window_s": 60.0,
    "hello_timeout_s": 30.0,
    "drain_timeout_s": 30.0,
    "retiring_max": 3,
    "retire_max_s": 21600.0,
    "max_line_bytes": 16 * 1024 * 1024,
    "init_max_age_s": 300.0,
    "hard_restart": 0,
    "announce": 1,
    "stale_swap": 1,
    "stale_check_every_s": 2.0,
    "observe_timeout_s": 10.0,
    "observe_silent_sessions": 2,
    "observe_cache_rows": 64,
    "observe_cache_days": 90,
}
CEILINGS = {
    "restart_max": 20,
    "restart_window_s": 3600.0,
    "hello_timeout_s": 300.0,
    "drain_timeout_s": 600.0,
    "retiring_max": 16,
    "retire_max_s": 86400.0,
    "max_line_bytes": 64 * 1024 * 1024,
    "init_max_age_s": 7 * 86400.0,
    "hard_restart": 2,
    "announce": 1,
    "stale_swap": 1,
    "stale_check_every_s": 3600.0,
    "observe_timeout_s": 300.0,
    "observe_silent_sessions": 20,
    "observe_cache_rows": 1024,
    "observe_cache_days": 3650,
}
_FLOORS = {  # a smaller value would defeat the limit it sets (a window no start can fall in)
    "restart_max": 0,
    "restart_window_s": 1.0,
    "hello_timeout_s": 0.1,
    "drain_timeout_s": 0.1,
    "retiring_max": 1,
    "retire_max_s": 1.0,
    "max_line_bytes": 1024,
    "init_max_age_s": 0,
    "hard_restart": 0,
    "announce": 0,
    "stale_swap": 0,
    "stale_check_every_s": 0,
    "observe_timeout_s": 0.05,
    "observe_silent_sessions": 1,
    "observe_cache_rows": 0,
    "observe_cache_days": 1,
}


def clamp(raw: Any) -> dict[str, Any]:
    """The usable entries of a `limits` object: a number in range, clamped to its ceiling."""
    out: dict[str, Any] = {}
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        if key not in DEFAULTS or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        # an int is cut to [-1, ceiling] before `isfinite`: a 400-digit int overflows it
        num = min(max(value, -1), CEILINGS[key]) if isinstance(value, int) else value
        if not math.isfinite(num) or num < _FLOORS[key]:
            continue
        capped = min(num, CEILINGS[key])
        out[key] = int(capped) if isinstance(DEFAULTS[key], int) else float(capped)
    return out


def limits_for(repo: Path) -> dict[str, Any]:
    data = S.read(repo)
    return {**DEFAULTS, **clamp(data.get("limits") if data else None)}
