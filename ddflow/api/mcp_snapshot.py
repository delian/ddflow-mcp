"""Where the MCP interface snapshot is written (SU-init-fast): the one place that touches the file.

The surface that builds the snapshot (`surfaces.ifacesnap`) reaches the filesystem only through
the api. The directory is the project's machine-local one and ignores itself, so the snapshot
is never committed; the write is atomic, so the shim never reads half a file.

The snapshot also carries the shim's settings (`limits`): the shim cannot read ddflow's config. They
must not wait for the next whole snapshot (B3c1a12e3fd): `refresh_limits` renews them alone, after
`ddflow config` wrote a setting and whenever a worker starts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config
from ..infra import fsio
from ..mcpshim import snapshot as shim_snapshot
from ..mcpshim.limits import RESTART_AUTO, RESTART_OFF, RESTART_ON_UPGRADE


def write(repo: Path | str, text: str) -> Path:
    """Replace the snapshot of `repo` with `text`; returns the path written."""
    target = shim_snapshot.path(repo)
    fsio.ensure_ignored_dir(target.parent, comment="ddflow machine-local state: never committed")
    fsio.replace_text(target, text)
    return target


#: `[mcp].shim_hard_restart` as the number the shim reads.
_HARD_RESTART = {"off": RESTART_OFF, "on_upgrade": RESTART_ON_UPGRADE, "auto": RESTART_AUTO}


def limits(repo: Path | str) -> dict[str, Any]:
    """The shim's limits as the `[mcp]` knobs give them (the shim clamps what it reads)."""
    try:
        cfg = Config.load(Path(repo))
        mcp = cfg.mcp
        return {
            "restart_max": mcp.shim_restart_max,
            "restart_window_s": mcp.shim_restart_window_s,
            "hello_timeout_s": mcp.shim_hello_timeout_s,
            "drain_timeout_s": mcp.shim_drain_timeout_s,
            "retiring_max": mcp.shim_retiring_max,
            "retire_max_s": mcp.shim_retire_max_s,
            "max_line_bytes": mcp.shim_max_line_bytes,
            "init_max_age_s": mcp.init_snapshot_max_age_s,
            "announce": int(mcp.announce_list_changed),
            "stale_swap": int(mcp.on_upgrade != "off"),  # B183a60f80a: swap a stale worker
            "hard_restart": _HARD_RESTART[mcp.shim_hard_restart],
            "stale_check_every_s": mcp.shim_stale_check_every_s,
            "observe_timeout_s": mcp.observe_timeout_s,
            "observe_silent_sessions": mcp.observe_silent_sessions,
            "observe_cache_rows": mcp.observe_cache_rows,
            "observe_cache_days": mcp.observe_cache_days,
            "tools_list_ttl_ms": mcp.tools_list_ttl_ms,  # for the worker; the shim ignores it
        }
    except (OSError, ValueError, LookupError, AttributeError, TypeError):
        return {}  # an unreadable config: the shim falls back to its defaults


def refresh_limits(repo: Path | str) -> bool:
    """Bring the settings in the snapshot up to date, and nothing else in it. True when it wrote.
    Never raises: without it the next whole snapshot has them."""
    try:
        data, now = shim_snapshot.read(repo), limits(repo)
        if data is None or not now or data.get("limits") == now:
            return False
        write(repo, shim_snapshot.dumps({**data, "limits": now}))
    except (OSError, ValueError, TypeError):
        return False
    return True
