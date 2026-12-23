"""`ddflow procs`, declared once: the ledger of processes ddflow started and its reaper.

`surfaces/parsers/by_convention.py` adds the command-line half and `surfaces/tools/__init__.py`
the MCP entry (D-unify 4): one action on the existing `ddflow_view` family, no new tool."""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("procs",),
        summary="processes ddflow started, their orphans; stop the orphans on request",
        tool="ddflow_procs",
        family="ddflow_view",
        action="procs",
        wire_shape=(["procs"], {}),
        tier="all",
        help_group="view",
        description=(
            "Process ledger: processes ddflow started and recorded (boot, pid, start time, owner). "
            "`reap` stops only ledgered orphans, identity re-checked at the signal; processes "
            "ddflow did not record are only listed. `record` enrols a descendant of the caller."
        ),
        call=lambda repo, a, agent: _api().run_procs(
            repo,
            orphans=bool(a.get("orphans")),
            reap=bool(a.get("reap")),
            lookalikes=bool(a.get("lookalikes")),
            record=int(a.get("record") or 0),
            kind=a.get("kind") or "",
            lifetime=a.get("lifetime") or "ephemeral",
            owner_pid=int(a.get("owner_pid") or 0),
            agent=agent,
        ),
        payload=("open", "entries", "lookalikes", "reaped", "recorded", "tiers", "text"),
        render=lambda out, a: out.data["text"],
        params=(
            Param(
                "orphans",
                type="boolean",
                help="Only orphans.",
                cli_help="only the orphans",
                default=False,
            ),
            Param(
                "reap",
                type="boolean",
                help="Stop orphans.",
                cli_help="stop the orphans",
                default=False,
            ),
            Param(
                "lookalikes",
                type="boolean",
                help="List unrecorded lookalikes.",
                cli_help="also list unrecorded lookalikes (never stopped)",
                default=False,
            ),
            Param(
                "record",
                type="integer",
                help="Record this pid (a descendant of the caller).",
                cli_help="record a process you started",
                default=0,
            ),
            Param(
                "kind",
                help="With record: lane, gate, ci, job.",
                cli_help="with --record: lane, gate, ci, job",
                default="",
            ),
            Param(
                "lifetime",
                help="With record.",
                cli_help="with --record",
                choices=("ephemeral", "durable", "shared-daemon"),
                default="ephemeral",
            ),
            Param(
                "owner_pid",
                type="integer",
                help="With record: owning pid.",
                cli_help="with --record: the owning pid",
                default=0,
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
