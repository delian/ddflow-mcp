"""The MCP tool timeout a lane's private config sets for ddflow's server (B-lane-mcp-timeout-under-load).

One place, driven by the harness descriptor (`[mcp].tool_timeout_*`): a key inside the server
entry, or a variable the agent process reads. A descriptor that names neither writes nothing
(unverified is never guessed)."""

from __future__ import annotations

from typing import Any

from .. import harnessreg as HR


def _value(m: HR.Mcp) -> int:
    return m.tool_timeout_s * (1000 if m.tool_timeout_unit == "ms" else 1)


def with_timeout(m: HR.Mcp, entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` plus the descriptor's per-server timeout key (a copy; unchanged when none)."""
    if not (m.tool_timeout_key and m.tool_timeout_s):
        return dict(entry)
    return {**entry, m.tool_timeout_key: _value(m)}


def launch_env(m: HR.Mcp) -> dict[str, str]:
    """The variable the AGENT process reads for its tool timeout ({} when the descriptor has a key)."""
    if not (m.tool_timeout_env and m.tool_timeout_s):
        return {}
    return {m.tool_timeout_env: str(_value(m))}


def with_approval(m: HR.Mcp, entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` plus the descriptor's tool-approval key (a copy; unchanged when none)."""
    if not (m.tool_approval_key and m.tool_approval_value):
        return dict(entry)
    return {**entry, m.tool_approval_key: m.tool_approval_value}
