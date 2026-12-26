"""Build and write the MCP interface snapshot from a live `Server` (SU-init-fast).

`build` collects what `mcpshim.snapshot` serves: it asks the server for its own `tools/list` and
`prompts/list` replies (so the snapshot cannot drift from them), takes the capabilities,
identity and protocol versions from `mcp_protocol`, and the digest from `ifacedigest`.
`refresh` writes only when something it serves changed, so a restart that changes
nothing leaves the file (and the shim's page cache) alone.

`instructions` is the TEXT the shim will serve at `initialize`: the caller passes the stable
rendering. The volatile parts (crash leftovers, the upgrade notice) belong in the first tool
result footer, not here (SU-init-fast-hook).
"""

from __future__ import annotations

import time
from typing import Any

from ..api import mcp_snapshot
from ..config import Config
from ..core.version import running as running_version
from ..mcpshim import snapshot as S
from ..mcpshim.limits import RESTART_AUTO, RESTART_OFF, RESTART_ON_UPGRADE
from . import ifacedigest as D
from . import mcp_protocol as proto

#: `[mcp].shim_hard_restart` as the number the shim reads.
_HARD_RESTART = {"off": RESTART_OFF, "on_upgrade": RESTART_ON_UPGRADE, "auto": RESTART_AUTO}


def limits(server: Any) -> dict[str, Any]:
    """The shim's limits as the `[mcp]` knobs give them (the shim clamps what it reads)."""
    try:
        cfg = Config.load(server.repo)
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


def build(server: Any, *, instructions: str) -> dict[str, Any]:
    """The snapshot of `server`'s tier with `instructions` as its initialize text, the client
    it was written for (the tier follows the client) and the shim's limits. `digest` is of this
    tier; `interface` is of all, as in a worker's hello, for the shim to compare: of a server of
    its own, because taking it switches the tier and `server` may be answering a request."""
    info = getattr(server, "client_info", None)
    name = info.get("name", "") if isinstance(info, dict) else ""
    return {
        "form": S.FORM,
        "version": running_version(),
        "digest": D.digest(D.live_snapshot(server)),
        "tier": server.tier,
        "client": name if isinstance(name, str) else "",
        "limits": limits(server),
        "protocols": list(proto.SUPPORTED_PROTOCOLS),
        "modern_protocols": list(proto.MODERN_PROTOCOLS),
        "capabilities": proto.capabilities(getattr(server, "list_changed", False)),
        "server_info": dict(proto.SERVER_INFO),
        "instructions": instructions,
        "tools": server._m_tools_list({"id": 0}, False)["result"]["tools"],
        "prompts": server._m_prompts_list({"id": 0}, False)["result"]["prompts"],
        "interface": D.surfaces_digest(type(server)(server.repo)),
    }


def drift(server: Any, data: dict[str, Any]) -> list[str]:
    """Where the replies the shim would serve from `data` differ from the live server's own.
    Empty when they agree (the instructions text is the caller's, so it is not compared)."""
    # The protocol module is where `Server._m_initialize` and `_discover` get these from; asking
    # them directly keeps this check from touching the live connection's state.
    found: list[str] = []
    lc = bool(getattr(server, "list_changed", False))
    for want in (*proto.SUPPORTED_PROTOCOLS, ""):  # every version a client may ask for, and none
        live_init = proto.initialize_result(proto.legacy_version(want), "", list_changed=lc)
        mine = S.initialize_result(data, want)
        found += [
            f"initialize[{want}].{k}"
            for k in ("protocolVersion", "capabilities", "serverInfo")
            if mine[k] != live_init[k]
        ]
    live_disc = proto.discover("", list_changed=lc)
    mine_disc = S.discover_result(data)
    found += [
        f"discover.{k}"
        for k in ("supportedVersions", "capabilities")
        if mine_disc[k] != live_disc[k]
    ]
    if S.tools_list_result(data) != server._m_tools_list({"id": 0}, False)["result"]:
        found.append("tools/list")
    if S.prompts_list_result(data) != server._m_prompts_list({"id": 0}, False)["result"]:
        found.append("prompts/list")
    return found


def write(server: Any, *, instructions: str) -> bool:
    """Write the snapshot unconditionally; True. Refuses (ValueError) a snapshot whose replies
    would not match the live server's: a shim must never serve what the worker would not."""
    data = build(server, instructions=instructions)
    if wrong := S.problems(data) or drift(server, data):
        raise ValueError(f"the interface snapshot would not reproduce: {', '.join(wrong)}")
    data["written_at"] = round(time.time(), 3)
    mcp_snapshot.write(server.repo, S.dumps(data))
    return True


def refresh(server: Any, *, instructions: str) -> bool:
    """Write only if the stored snapshot is missing, invalid, or differs in anything it serves
    (compared whole, not by digest: prompt titles and descriptions are served but are not in the
    interface digest). True when it wrote."""
    new = build(server, instructions=instructions)
    old = S.read(server.repo)
    if old is not None and {k: v for k, v in old.items() if k != "written_at"} == new:
        return False
    return write(server, instructions=instructions)
