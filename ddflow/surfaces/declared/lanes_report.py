"""`ddflow coordinator-report`: the hourly check in one bounded read (AA-coordinator-report).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool);
the work is `services/lanes/report.py`, composed over the `ddflow delta` sections.

Ports and adapters: no new port; this module only declares the command. The use case that loads
the log, reads the clock (`adapters.clock`) and hands the delta section builders to the service
is `api/reporting/coordinator.py`. The name is
`coordinator-report` because `ddflow report ITEM` (the completion report) owns `report`.
"""

from __future__ import annotations

from ..registry import Command, Param
from ..tools._common import _api


def _text(out, a) -> str:
    return out.data.get("text") or out.reason


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("coordinator-report",),
        summary="the hourly check in one bounded read",
        tool="ddflow_coordinator_report",
        via=("ddflow_coordinator_report",),
        family="ddflow_view",
        action="coordinator_report",
        tier="all",
        help_group="Reading the queue",
        description="The hourly check in under 60 lines: lanes, main, approvals, running gates, new bugs, merges.",
        wire_shape=(["coordinator-report", "--since", "2020-01-01"], {"since": "2020-01-01"}),
        call=lambda repo, a, agent: _api().reporting.coordinator_report(
            repo,
            since=a.get("since") or "",
            rows=int(a.get("rows") or 0),
            lines=int(a.get("lines") or 0),
            items=str(a.get("items") or ""),
            merges=int(a.get("merges") or 0),
            agent=agent,
        ),
        payload=(
            "since",
            "now",
            "lanes",
            "main",
            "approvals",
            "running",
            "items",
            "bugs",
            "merges",
            "unreadable",
            "text",
        ),
        render=_text,
        params=(
            Param(
                "since",
                help="",
                cli_help="a duration back (90m, 24h) or a date or time; default [delta].coordinator_since",
                default="",
            ),
            Param(
                "rows",
                type="integer",
                help="",
                cli_help="most rows per part, and running items inspected (default [delta].rows)",
                default=0,
            ),
            Param(
                "lines",
                type="integer",
                help="",
                cli_help="most lines of text (default [delta].coordinator_lines)",
                default=0,
            ),
            Param(
                "items",
                help="Comma-separated item ids to watch: state, gate step, holder, heartbeat, last merge.",
                cli_help="ID,ID: add each item's state, gate step, holder, heartbeat and merge line (bounded by --rows)",
                default="",
            ),
            Param(
                "merges",
                type="integer",
                help="List the last N merges instead of the window's.",
                cli_help="list the last N merges, whatever --since says (default: the window's)",
                default=0,
            ),
        ),
    ),
)
