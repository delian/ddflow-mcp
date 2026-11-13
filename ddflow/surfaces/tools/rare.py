"""The rarely used tools (MTD-move-rare-tools-out-of-default): out of the always-on lists.

A tool here is NOT advertised by the flat `all` tier, and an OPTIONAL argument of a rare tool is
left out of its family's union schema — unless it is a joined per-action parameter that keeps its
clause (its `action` itself stays in the family enum and description: `ddflow_doctor` still offers
`action=hooks`). A REQUIRED argument is always listed, and nothing hard is removed: every one stays
callable by its own name and by its family `action`, and `[mcp].tools = full` lists them flat. The
set is a frozen table of the tools an agent's daily loop never reaches (research section 2);
`tests/test_mcp_rare_tools.py` pins that each is a real tool, still routed and still callable.
"""

from __future__ import annotations

PREFIX = "ddflow_"

#: Largest first: hooks, metrics, perf are about 7 KB of the flat list on their own.
RARE_TOOLS = frozenset(
    PREFIX + n
    for n in (
        "hooks metrics perf vigil digest dispatch restart kill bug_duplicate paths"
    ).split()
)
