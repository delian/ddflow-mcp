"""The report template the launch brief ends with: the fixed six-line form a subagent files.

Subagent reports are the lead's single largest avoidable cost, so the launch brief does not
just say "run the report command" -- it states the form the report must take, and repeated
wake-ups report only the delta. Two tests hold it honest: the brief's report section names the
template (so the agent knows before it works), and the template lints a fixture report the
same way the lead reads one.
"""

from __future__ import annotations

import re

from ddflow.services import agent_brief as AB
from ddflow.services import prompts as P

BRIEF = P.builtin_dir() / "agent_brief.md"


def _report_section() -> str:
    tmpl = P.Template("agent_brief", BRIEF.read_text(encoding="utf-8"), "shipped", BRIEF)
    return dict(AB.split(tmpl.text))["report"]


def _report_lines(report: str) -> list[str]:
    """The lines of a rendered report that carry content: blank and table lines out."""
    return [ln for ln in report.splitlines() if ln.strip() and not ln.startswith("|")]


def lint(report: str) -> list[str]:
    """Why a fixture report breaks the template, or [] when it follows it."""
    problems = []
    lines = _report_lines(report)
    if len(lines) > 6:
        problems.append("more than 6 lines")
    if any(ln.startswith("|") for ln in report.splitlines()):
        problems.append("contains a table")
    text = "\n".join(lines)
    for token in ("verdict", "item", "gate", "blockers?", "pointer"):
        if not re.search(rf"\b{token}\b", text):
            problems.append(f"missing {token}")
    return problems


def test_the_brief_report_section_names_the_six_line_template():
    sec = _report_section()
    for must in ("6 lines", "blockers", "pointer", "wake-up", "table"):
        assert must in sec, f"the report section does not name {must!r}"


def test_a_fixture_report_over_the_cap_is_flagged():
    report = "\n".join(f"line {i}" for i in range(1, 9))
    assert "more than 6 lines" in lint(report)


def test_a_fixture_report_missing_a_field_is_flagged():
    report = "landed abc123\ngates all passed\nno blockers\nevidence: tests/test.py"
    assert "missing item" in lint(report)


def test_a_fixture_report_following_the_template_lints_cleanly():
    report = (
        "verdict: landed\nitem T1\ngate research passed\nblockers: none\npointer: tests/test.py"
    )
    assert lint(report) == []


def _sections() -> list[tuple[str, str]]:
    tmpl = P.Template("agent_brief", BRIEF.read_text(encoding="utf-8"), "shipped", BRIEF)
    return list(AB.split(tmpl.text))


def test_the_report_section_is_the_last_of_the_brief():
    """The brief ENDS with the report template, so it is the last thing the agent reads."""
    assert _sections()[-1][0] == "report"


def test_the_report_template_fits_the_launch_brief_budget():
    """The template adds to the brief, so its section and the whole shipped brief stay inside
    the launch brief's cap (`[session].agent_brief_max_chars`, 9,000 by default)."""
    from ddflow.config import Config

    sections = _sections()
    report = dict(sections)["report"]
    assert len(report) <= 700, f"the report section grew to {len(report)} chars"
    assert sum(len(b) for _, b in sections) <= Config().session.agent_brief_max_chars


def test_the_brief_does_not_demand_the_longer_report_form_verbatim():
    """The 6-line template and the eight-line `--brief` report must not contradict: the brief
    says to condense the report's facts, not to emit its output as is."""
    sec = _report_section()
    assert "condense" in sec
    assert "end your run with that output" not in sec
    assert "nothing before or after it" not in sec
