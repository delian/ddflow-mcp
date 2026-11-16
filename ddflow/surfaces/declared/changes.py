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
        description="Changes. since: last|mark|date; op: mine|others|weakening|ack.",
        wire_shape=((["changes"], {})),
        call=_call,
        payload=("entries", "total", "binding", "reader"),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL)),
        flag_exempt={
            f: "CLI flag; over MCP it is op=<name>"
            for f in ("--mine", "--others", "--ack", "--weakening")
        },
        params=(
            Param("since", help="Changed at/after this ISO date.", default=""),
            Param("kind", help="Kinds.", default=""),
            Param("mine", type="boolean", cli_only=True, help="Only my own changes."),
            Param("others", type="boolean", cli_only=True, help="Only other readers' changes."),
            Param("all", type="boolean", help="All."),
            Param("ack", type="boolean", cli_only=True, help="Mark everything seen unread."),
            Param(
                "weakening",
                type="boolean",
                cli_only=True,
                help="Agent changes awaiting the operator.",
            ),
            Param("limit", type="integer", help="Newest.", default=0),
        ),
    ),
)
