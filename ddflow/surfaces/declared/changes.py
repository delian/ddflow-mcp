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
        description="The change feed: records that changed since this reader last looked "
        "(its own changes left out). BINDING changes (a rule or decision to follow, an agent "
        "weakening awaiting the operator) come first in the brief, at claim, and through the "
        "prompt hook or an MCP `note:`; this is the explicit door. Default `since` is `last`: "
        "it lists what was not yet delivered and marks it seen. `all` or a Lamport mark/date "
        "reads without moving the cursor; `ack` moves it without reading; `weakening` lists "
        "the agent changes awaiting the operator's acknowledgement. Every line is somebody's "
        "words, redacted and fenced as data.",
        wire_shape=((["changes"], {})),
        call=_call,
        payload=("entries", "total", "binding", "reader"),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL)),
        params=(
            Param(
                "since",
                help="Changed at/after this ISO date. changes: last (default), a Lamport mark, or a date.",
                default="",
            ),
            Param("kind", help="Comma-separated record kinds: rule, decision, lesson.", default=""),
            Param("mine", type="boolean", help="Only my own changes."),
            Param("others", type="boolean", help="Only other readers' changes."),
            Param("all", type="boolean", help="Every change in the log; the cursor stays."),
            Param("ack", type="boolean", help="Mark everything seen without reading it."),
            Param("weakening", type="boolean", help="Agent weakenings awaiting the operator."),
            Param("limit", type="integer", help="Newest N entries (0 = all).", default=0),
        ),
    ),
)
