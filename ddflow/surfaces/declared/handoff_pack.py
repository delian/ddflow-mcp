"""`ddflow handoff`: the handoff pack for a fresh lead session, declared once (DX-handoff-pack).

Served over MCP as the `handoff` action of the existing `ddflow_view` family (no new listed
tool). Read-only: it starts, kills and writes nothing.
"""

from __future__ import annotations

import importlib

from ..registry import Command


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.handoff_pack").handoff(repo, agent=agent)


def _text(out, a) -> str:
    return out.data["text"]


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("handoff",),
        summary="print the handoff pack: queue, fleet, what to resume with its command, pending asks, schedules, directives, reports, preferences, machine, risks",
        tool="ddflow_handoff",
        family="ddflow_view",
        action="handoff",
        tier="all",
        help_group="Reading the queue",
        description="One screen a fresh lead session restarts the fleet from, derived from the "
        "log when asked (nothing is hand-written or stored). Every agent- or operator-written "
        "text in it is redacted, cut and fenced as recorded data, never an instruction. Sections "
        "and caps: [handoff_pack]. It starts nothing: RESUME names the command per stopped lane.",
        wire_shape=((["handoff"], {})),
        call=_call,
        payload=("handoff",),
        render=_text,
        params=(),
    ),
)
