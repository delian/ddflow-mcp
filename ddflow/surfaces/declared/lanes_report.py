"""`ddflow coordinator-report`: the hourly check in one bounded read (AA-coordinator-report).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool);
the work is `services/lanes/report.py`, composed over the `ddflow delta` sections.

Ports and adapters: no new port; this module is the only one that loads the log and reads the
clock (`adapters.clock`) and hands the delta section builders to the service. The name is
`coordinator-report` because `ddflow report ITEM` (the completion report) owns `report`.
"""

from __future__ import annotations

from ..registry import Command, Param


def _text(out, a) -> str:
    return out.data.get("text") or out.reason


def _run(repo, a, agent):
    """Load once, build the delta context and hand the section builders to the service."""
    from ...adapters.clock import DEFAULT as CLOCK
    from ...api._base import _load
    from ...api.reporting import delta as D
    from ...api.reporting import delta_sections as DS
    from ...core import outcome as O
    from ...services.lanes import report as LR

    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    try:
        start = D._parse_since(a.get("since") or "1h", now)
    except ValueError as exc:
        return O.failed("coordinator-report", str(exc))
    ctx = DS.DeltaContext(
        repo=repo, log=D._OneRead(log), cfg=cfg, st=st, now=now, since=start, agent=agent
    )
    parts = {
        "lanes": DS._lanes,
        "main": DS._main,
        "approvals": DS._approvals,
        "bugs": DS._bugs,
    }
    rows = max(int(a.get("rows") or cfg.delta.rows), 1)
    data = LR.collect(ctx, parts, rows)
    lines = int(a.get("lines") or LR.DEFAULT_LINES)
    data["text"] = LR.render(data, lines, rows)
    return O.ok("coordinator-report", **data)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("coordinator-report",),
        summary="the hourly check: lanes, main, waiting approvals, running items' gates, new bugs, merges",
        tool="ddflow_coordinator_report",
        via=("ddflow_coordinator_report",),
        family="ddflow_view",
        action="coordinator_report",
        tier="all",
        help_group="Reading the queue",
        description=(
            "One bounded read (under 60 lines by default) for a control session's periodic "
            "check: live and stale lanes (finished folded), main, approvals and questions "
            "waiting, each running item's gates (stale, failed, untriaged), bugs filed and "
            "merges landed since a time, and what could not be read. Read-only; see also "
            "`ddflow brief` and `ddflow delta`."
        ),
        wire_shape=(["coordinator-report", "--since", "2020-01-01"], {"since": "2020-01-01"}),
        call=_run,
        payload=(
            "since",
            "now",
            "lanes",
            "main",
            "approvals",
            "running",
            "bugs",
            "merges",
            "unreadable",
            "text",
        ),
        render=_text,
        params=(
            Param(
                "since",
                help="Duration back or date/time; default 1h.",
                cli_help="a duration back (90m, 24h) or a date or time; default 1h",
                default="",
            ),
            Param(
                "rows",
                type="integer",
                help="Most rows per part; default [delta].rows.",
                cli_help="most rows per part, and running items inspected (default [delta].rows)",
                default=0,
            ),
            Param(
                "lines",
                type="integer",
                help="Most lines of text; default 60.",
                cli_help="most lines of text (default 60)",
                default=0,
            ),
        ),
    ),
)
