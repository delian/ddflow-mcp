"""The ONE MCP action for scheduled jobs: `ddflow_task action=schedule` (B-sched-author).

`ddflow schedule` (alias `jobs`) has a CLI parser of its own (`surfaces/commands/schedule.py`); its MCP
half is declared here ONCE: a single tool whose `args` array is `verb [words] field=value @option=value`,
as `ddflow_record` takes a record kind, so the tool's schema stays small and `tools/list` grows by one
member of an existing family (never a top-level tool). Every CLI leaf is routed to it below and every
CLI flag is an `args` item, so the parity ratchet holds without a CLI-only exemption.
"""

from __future__ import annotations

import importlib

from ..registry import Command, Param
from .schedule_words import FLAGS, LEAVES, TOOL


def _call(repo, a: dict, agent: str):
    # By name at call time: the tool table must load without the api (test_declared_commands).
    sx = importlib.import_module("ddflow.surfaces.commands.schedule_args")
    return sx.run_args(repo, a.get("args") or [], agent=agent)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("schedule",),
        summary="manage scheduled jobs (alias jobs)",
        tool=TOOL,
        tier="all",
        family="ddflow_task",
        action="schedule",
        help_group="Shaping the work",
        description="Scheduled jobs. args: VERB words field=value @opt=value (ddflow_help schedule)",
        flag_exempt=dict.fromkeys(
            FLAGS,
            "the tool takes it in `args`: a field=value item (`cron=30 4 * * mon`, `title=...`) or an @option=value item (`@reason=...`, `@dry_run=true`)",
        ),
        call=_call,
        wire_shape=(["schedule", "binding"], {"args": ["binding"]}),
        payload="",
        params=(
            Param(
                "args",
                type="array",
                repeat=True,
                help="VERB words field=value",
                mcp_only=True,
            ),
        ),
    ),
    # `jobs` is the same command: it is served by the same tool.
    Command(path=("jobs",), via=(TOOL,)),
    # Every CLI leaf is served by the tool (the second word names the argument that selects it).
    *(
        Command(path=(word, *leaf), via=(TOOL, "args"))
        for word in ("schedule", "jobs")
        for leaf in LEAVES
    ),
)
