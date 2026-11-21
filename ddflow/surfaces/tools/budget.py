"""MCP `tools/list` budget: the reported byte and count per profile and tier.

`tools/list` is paid for in context by every client, so its size is worth reporting. Per
D-mcp-budget-report the number is REPORT ONLY — `ddflow doctor` shows it and nothing ever
fails for being over a report line. The single ratchet that remains is the `core` tier
(the flat tier a session actually pays for at start), and it lives in
tests/test_mcp_tool_budget.py (`CORE_BUDGET`), not here. A new command joins an existing
family action group (`families.py`) rather than adding a top-level tool, which is what
keeps the reported number from growing one tool per verb.
"""

from __future__ import annotations

import importlib
import json
from typing import Any

#: Reported in this order: the three profiles (the diet surface) then the three flat tiers.
REPORTED = ("lean", "families", "hot+families", "core", "standard", "all")


def _profiles():
    return importlib.import_module("ddflow.surfaces.tools.profiles")


def _tiers():
    return importlib.import_module("ddflow.surfaces.tools.tiers")


def listing(name: str) -> list[dict[str, Any]]:
    """The `tools/list` entries ``name`` advertises, as the server serves them with output
    schemas off (the default), byte-for-byte the list a client loads."""
    mcp = importlib.import_module("ddflow.surfaces.mcp")
    advertised = _tiers().tier_tools(name)
    tools = [
        {
            "name": n,
            "description": mcp.TOOLS[n]["description"],
            "inputSchema": mcp._schema(mcp.TOOLS[n]),
        }
        for n, _ in sorted(mcp.TOOLS.items())
        if n in advertised
    ]
    if name in _profiles().PROFILES:  # the family tools are not in `TOOLS`
        tools = sorted((*tools, *_profiles().family_entries(name)), key=lambda t: t["name"])
    return tools


def cost(tools: list[dict[str, Any]]) -> dict[str, int]:
    """`{"tools": N, "bytes": M}`: the tool count and the UTF-8 byte size of the compact JSON."""
    return {
        "tools": len(tools),
        "bytes": len(json.dumps({"tools": tools}, separators=(",", ":")).encode("utf-8")),
    }


def measure() -> dict[str, dict[str, int]]:
    """`name -> {"tools": N, "bytes": M}` for every reported profile and tier.

    Built from the live registry the same way `tools/list` is, so the reported bytes are the
    bytes a client actually loads (all-ASCII descriptions today: a code point is a byte)."""
    return {name: cost(listing(name)) for name in REPORTED}


def reported_line(measured: dict[str, dict[str, int]]) -> str:
    """One report line for `ddflow doctor`: every profile and tier, byte and count."""
    bits = ", ".join(
        f"{name} {m['tools']} tools / {m['bytes']} bytes" for name, m in measured.items()
    )
    return f"MCP tools/list: {bits}"


#: What a broken registry read raises: `report` says it could not measure instead of failing.
_MEASURE_ERRORS = (
    ImportError,
    OSError,
    LookupError,
    AttributeError,
    RuntimeError,
    TypeError,
    ValueError,
)


def report() -> str:
    """`reported_line(measure())`, or a said failure: a report-only number must never crash
    the caller on its own measuring (D-mcp-budget-report)."""
    try:
        return reported_line(measure())
    except _MEASURE_ERRORS as exc:  # a report-only number never crashes its caller
        return f"MCP tools/list: could not be measured ({type(exc).__name__}: {exc})"
