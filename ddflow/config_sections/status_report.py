"""The `[status_report]` section: the periodic status report (AE-status-report-job).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("status_report")
@dataclass
class StatusReportConfig:
    """The report ddflow builds itself while work runs (D-periodic-status-report)."""

    enabled: bool = knob(
        True,
        doc="Whether ddflow builds a periodic status report while lanes or jobs are running (default true). false stops every delivery; `ddflow status-report` still answers when asked.",
    )
    interval_s: int = knob(
        3600,
        doc="Seconds between two periodic status reports while work runs (default 3600, at least 60). Reports missed while nothing called ddflow merge into ONE covering the time since the last.",
        check=int_at_least(60),
    )
    while_idle: bool = knob(
        False,
        doc="Whether the report also comes every interval with no live lease and no running job (default false).",
    )
    urgent: bool = knob(
        True,
        doc="Whether a new item waiting for a person (an approval, a question, an operator queue entry) sends a report without waiting for the interval (default true). Waiting items are always listed first.",
    )
    sections: list[str] = knob(
        factory=list,
        doc="The sections of the report, in order: any of approvals, digest, main, lanes, recovery, jobs, progress, bugs, changes, cost (as in `ddflow delta`) and checklist. Empty (default) means all of them. Leave one out to remove it. A section that waits on a person is moved to the front. An unknown name is reported as an unavailable section.",
    )
    checklist: list[str] = knob(
        factory=list,
        doc='Your own lines to check, printed with every report as "[ ] text" (default none). Shown at the end unless `sections` places "checklist".',
    )
    recover: bool = knob(
        True,
        doc="Whether a due report also starts the safe recovery pass for crashed or interrupted work (default true), under the same [recover] rules as at session start.",
    )
    in_brief: bool = knob(
        True,
        doc="Whether `ddflow brief` shows the latest undelivered report once per agent (default true). The fallback delivery when no [wake].sink is set.",
    )
    brief_chars: int = knob(
        2000,
        doc="The report is cut to this many characters in the brief (default 2000); 0 does not cut.",
        check=int_at_least(0),
    )
    retry_s: int = knob(
        600,
        doc="Least seconds between two attempts of an automatic call to start a report pass that has not reported yet, failed starts included (default 600).",
        check=int_at_least(0),
    )
