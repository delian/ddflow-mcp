"""`ddflow delta`: what changed since a time, section by section (AE-delta-report).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool);
the work is `api/reporting/delta.py`.
"""

from __future__ import annotations

from ..registry import Command, Param
from ..tools._common import _api


def _text(out, a) -> str:
    return out.data.get("text") or out.reason


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("delta",),
        summary="what changed since a time: approvals, main, lanes, recovery, jobs, progress, new bugs, cost",
        tool="ddflow_delta",
        family="ddflow_view",
        action="delta",
        tier="all",
        help_group="Reading the queue",
        description=(
            "One call for what changed since a time, as named sections (data for a template, "
            "short text for a person): approvals and questions, operator queue, main, lanes "
            "(live, stale, stopped), recoverable work, due and failed jobs, progress, new bugs "
            "by severity, changed rules and decisions, and cost (unavailable when unmeasured). "
            "A section that cannot be read says unavailable. Read-only."
        ),
        # a fixed window: the two surfaces read the clock at different moments
        wire_shape=(["delta", "--since", "2020-01-01"], {"since": "2020-01-01"}),
        call=lambda repo, a, agent: _api().reporting.delta_report(
            repo,
            since=a.get("since") or "",
            sections=a.get("sections") or "",
            full=bool(a.get("full")),
            agent=agent,
        ),
        payload=("since", "now", "sections", "needs_person", "text"),
        render=_text,
        params=(
            Param(
                "since",
                help="Duration back or date/time; default [delta].since.",
                cli_help="a duration back (90m, 24h) or a date or time; default [delta].since",
                default="",
            ),
            Param(
                "sections",
                help="Comma list; default [delta].sections.",
                cli_help="only these sections, comma separated, in this order",
                default="",
            ),
            Param(
                "full",
                type="boolean",
                help="Every detail line.",
                cli_help="print every detail line, not [delta].rows per section",
            ),
        ),
    ),
)
