"""`ddflow status-report`: the periodic status report on demand (AE-status-report-job).

Declared once as an ACTION of the existing `ddflow_job` tool (not in the lean tools/list); the work is
`api/reporting/status_report.py`.
"""

from __future__ import annotations

from ..registry import Command, Param
from ..tools._common import _api


def _text(out, a) -> str:
    return out.data.get("text") or out.reason


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("status-report",),
        summary="the periodic status report now, or only when it is due",
        tool="ddflow_status_report",
        via=("ddflow_status_report",),  # the parity check does not fold the verb's hyphen
        family="ddflow_job",
        action="status_report",
        tier="all",
        help_group="Reading the queue",
        description=(
            "The status report built from the [status_report] template (sections and your "
            "checklist), covering the time since the last one; what waits on a person first. "
            "With if_due (for a harness timer or scheduled task) exit 2 unless the interval "
            "passed or something new waits."
        ),
        wire_shape=(["status-report"], {}),
        call=lambda repo, a, agent: _api().reporting.periodic_report(
            repo, if_due=bool(a.get("if_due")), agent=agent
        ),
        payload=("since", "now", "sections", "needs_person", "text"),
        render=_text,
        params=(
            Param(
                "if_due",
                type="boolean",
                help="Only when due.",
                cli_help="only when the interval passed or something new waits for a person",
            ),
        ),
    ),
)
