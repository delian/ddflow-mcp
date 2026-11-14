"""The rarely used tools (MTD-move-rare-tools-out-of-default): out of the always-on lists.

A tool here is NOT advertised by the flat `all` tier, and an OPTIONAL argument of a rare tool is
left out of its family's union schema -- unless it is a joined per-action parameter that keeps its
clause (its `action` itself stays in the family enum and description: `ddflow_view` still offers
`action=perf`). A REQUIRED argument is always listed, and nothing hard is removed: every one stays
callable by its own name and by its family `action`, and `[mcp].tools = full` lists them flat.

The set is the knob `[mcp].rare_tools` (default `config_sections.mcp.MCP_RARE_TOOLS`, the measured
tail of the daily loop); `RARE_TOOLS` below is that default, what a caller that holds no config
gets. `tests/test_mcp_rare_tools.py` pins that each is a real tool, still routed and callable.
"""

from __future__ import annotations

from typing import Any

from ...config_sections.mcp import MCP_RARE_TOOLS

PREFIX = "ddflow_"

#: The default rare set (the knob's default).
RARE_TOOLS = frozenset(MCP_RARE_TOOLS)


def rare_of(cfg: Any) -> frozenset[str]:
    """The rare set of a loaded config: `[mcp].rare_tools` normalised to full tool names (a bare
    name gets the prefix). A config that cannot be read is the default set. A name this version
    does not know is kept here and matches nothing, so a newer release's shared config is harmless."""
    if cfg is None:
        return RARE_TOOLS
    names = (str(n).strip().lower() for n in cfg.mcp.rare_tools)
    return frozenset(n if n.startswith(PREFIX) else PREFIX + n for n in names if n)
