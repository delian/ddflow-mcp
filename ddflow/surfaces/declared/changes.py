"""`ddflow changes`: what changed in the log since you last looked (B-rc-changes).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool);
the work is `api/changes.py`, the doors are `services/hookdoors.py`.
"""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import CliPolicy, Command, Param


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.changes").report(repo, args, agent)


def _text(out, a) -> str:
    return importlib.import_module("ddflow.api.changes").text(out, a)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("changes",),
        summary="what changed in the log since you last looked: rules, decisions, lessons; binding first",
        tool="ddflow_changes",
        family="ddflow_view",
        action="changes",
        tier="all",
        help_group="Reading the queue",
        description=(
            "Records changed since you last looked, including milestones and exits for lanes "
            "you started. The starting point accepts last, a mark or a date."
        ),
        wire_shape=((["changes"], {})),
        call=_call,
        payload=("entries", "total", "binding", "reader"),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL)),
        flag_exempt=dict.fromkeys(
            ("--mine", "--others", "--ack", "--weakening", "--kind", "--limit"),
            "CLI flag; over MCP use which (mine|others|weakening|ack); kind and limit are CLI only",
        ),
        params=(
            Param("since", help="Changed at/after this ISO date.", default=""),
            Param("kind", cli_only=True, help="Kinds.", default=""),
            Param("which", mcp_only=True, help="mine|others|weakening|ack."),
            Param("mine", type="boolean", cli_only=True, help="Only my own changes."),
            Param("others", type="boolean", cli_only=True, help="Only other readers' changes."),
            Param("all", type="boolean", help="All."),
            Param("ack", type="boolean", cli_only=True, help="Mark all seen."),
            Param(
                "weakening",
                type="boolean",
                cli_only=True,
                help="Agent changes awaiting the operator.",
            ),
            Param("limit", type="integer", cli_only=True, help="Newest.", default=0),
        ),
    ),
)
