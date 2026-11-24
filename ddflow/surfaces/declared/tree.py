"""`ddflow tree` (alias `deps`): the dependency tree of phases, tasks and bugs (DX-tree-command).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool): its alias entry
in the full tool list costs about 170 session-start tokens, which the operator accepted by raising the
ceiling to 33800 (D-start-cost-ceiling-33800-2026-11-24). The work is `api/tree.py`, the pure core
`core/depstree.py`, the renderers `services/tree_render.py`.
"""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import CliPolicy, Command, Param


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.tree").report(repo, args, agent)


def _text(out, a) -> str:
    return importlib.import_module("ddflow.api.tree").text(out, a)


_PARAMS = (
    Param(
        "item",
        help="With coordinator: an item whose blocked-by chain to show.",
        cli_help="the item whose dependency tree to show (a bug shows its fix task's)",
    ),
    Param(
        "phase",
        help="Only under this phase id.",
        cli_help="the tasks of this phase, a bug under its fix task",
    ),
    Param(
        "state",
        help="Only this state.",
        cli_help="only rows in this state: open, ready, blocked, running, review, done (comma list)",
    ),
    Param("tag", help="Only this tag.", cli_help="only items with this tag"),
    Param(
        "depth",
        type="integer",
        help="Depth.",
        cli_help="levels of needs to walk (default [tree].depth)",
    ),
    Param("view", mcp_only=True, help="up|down|critical|mermaid."),
    Param(
        "up",
        type="boolean",
        cli_only=True,
        cli_help="what the item waits for (default), transitively",
    ),
    Param(
        "down",
        type="boolean",
        cli_only=True,
        cli_help="what waits for the item (reverse needs); with --up both",
    ),
    Param(
        "critical",
        type="boolean",
        cli_only=True,
        cli_help="the longest chain of open work (below --item, else in the whole queue)",
    ),
    Param(
        "mermaid",
        type="boolean",
        cli_only=True,
        cli_help="a Mermaid graph instead of the text tree",
    ),
    Param("no_bugs", type="boolean", cli_only=True, cli_help="leave the bugs out"),
    Param("wave", cli_only=True, cli_help="only wave N (the wave:N tag)"),
    Param(
        "max_rows",
        type="integer",
        cli_only=True,
        cli_help="most rows (default [tree].max_rows, else [output].max_rows)",
    ),
)
_PAYLOAD = ("view", "root", "rows", "truncated", "hint", "total", "text")
_EXEMPT = {
    "--up": "CLI spelling of view=up",
    "--down": "CLI spelling of view=down",
    "--critical": "CLI spelling of view=critical",
    "--mermaid": "CLI spelling of view=mermaid",
    "--wave": "a tag filter: over MCP pass tag=wave:N",
    "--no-bugs": "CLI only (tools/list byte budget)",
    "--max-rows": "CLI only (tools/list byte budget)",
}

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("tree",),
        summary="the dependency tree of phases, tasks and bugs: --item ID --up|--down, --critical, --phase P; text, --json or --mermaid",
        description="Dependency tree: item+view=up|down|critical, or phase; depth, state, tag bound it.",
        tool="ddflow_tree",
        family="ddflow_view",
        action="tree",
        tier="all",
        help_group="Reading the queue",
        wire_shape=((["tree"], {})),
        call=_call,
        payload=_PAYLOAD,
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL)),
        flag_exempt=_EXEMPT,
        params=_PARAMS,
    ),
    Command(
        path=("deps",),
        summary="alias of `ddflow tree`: the dependency tree of phases, tasks and bugs",
        reason="an alias of `ddflow tree`: ddflow_tree serves both",
        via=("ddflow_tree",),
        call=_call,
        payload=_PAYLOAD,
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL)),
        flag_exempt=_EXEMPT,
        params=_PARAMS,
    ),
)
