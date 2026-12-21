"""`ddflow procs`, declared once: the ledger of processes ddflow started and its reaper.

`surfaces/parsers/by_convention.py` adds the command-line half and `surfaces/tools/__init__.py`
the MCP entry (D-unify 4): one action on the existing `ddflow_view` family, no new tool."""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("procs",),
        summary="processes ddflow started (the ledger), its orphans and, on request, stop the orphans",
        tool="ddflow_procs",
        family="ddflow_view",
        action="procs",
        wire_shape=(["procs"], {}),
        tier="all",
        help_group="view",
        description=(
            "The process ledger: every process ddflow recorded starting (boot id, pid, kernel start "
            "time, command, owner, lifetime class). `--orphans` shows those whose owner is gone. "
            "`--reap` stops only those, SIGTERM then SIGKILL after the grace, re-checking each "
            "process's identity at the moment of the signal; a recycled pid, a changed command line "
            "or a live owner is never signalled, and `[procs].reap = off` stops nothing. "
            "`--lookalikes` lists unrecorded processes that look like a companion daemon: listed "
            "for a person, never stopped by ddflow. `--record PID --kind K` records a process the "
            "caller started (a descendant of this process or its parent; any other "
            "is refused)."
        ),
        call=lambda repo, a, agent: _api().procs(
            repo,
            orphans=bool(a.get("orphans")),
            reap=bool(a.get("reap")),
            lookalikes=bool(a.get("lookalikes")),
            record=int(a.get("record") or 0),
            kind=a.get("kind") or "",
            lifetime=a.get("lifetime") or "ephemeral",
            owner=a.get("owner") or "",
            owner_pid=int(a.get("owner_pid") or 0),
            agent=agent,
        ),
        payload=("open", "entries", "lookalikes", "reaped", "recorded", "text"),
        render=lambda out, a: out.data["text"],
        params=(
            Param(
                "orphans",
                type="boolean",
                help="Only the orphans.",
                cli_help="only the orphans",
                default=False,
            ),
            Param(
                "reap",
                type="boolean",
                help="Stop the orphans.",
                cli_help="stop the orphans (SIGTERM, then SIGKILL after [procs].grace_s)",
                default=False,
            ),
            Param(
                "lookalikes",
                type="boolean",
                help="Also list unrecorded companion-daemon lookalikes.",
                cli_help="also list unrecorded companion-daemon lookalikes (never stopped)",
                default=False,
            ),
            Param(
                "record",
                type="integer",
                help="Record this process as one ddflow-side work started (a descendant of the caller or its parent).",
                cli_help="record a process you started (a descendant of this process or its parent)",
                default=0,
            ),
            Param(
                "kind",
                help="With record: what started it (lane, gate, ci, companion, pty, job).",
                cli_help="with --record: what started it (lane, gate, ci, companion, pty, job)",
                default="",
            ),
            Param(
                "lifetime",
                help="With record: ephemeral (default), durable or shared-daemon.",
                cli_help="with --record: ephemeral (default), durable or shared-daemon",
                choices=("ephemeral", "durable", "shared-daemon"),
                default="ephemeral",
            ),
            Param(
                "owner",
                help="With record: the lane, session or item that owns it (default: you).",
                cli_help="with --record: who owns it (default: you)",
                default="",
            ),
            Param(
                "owner_pid",
                type="integer",
                help="With record: the owning process; the entry is an orphan once it is gone.",
                cli_help="with --record: the owning process; the entry is an orphan once it is gone",
                default=0,
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
