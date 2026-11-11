"""The report template the launch brief ends with: the fixed six-line form a subagent files.

Subagent reports are the lead's single largest avoidable cost, so the launch brief does not
just say "run the report command" -- it states the form the report must take, and repeated
wake-ups report only the delta. Two tests hold it honest: the brief's report section names the
template (so the agent knows before it works), and the template lints a fixture report the
same way the lead reads one.
"""

from __future__ import annotations

import re
from pathlib import Path

from conftest import run_cli

from ddflow.services import agent_brief as AB
from ddflow.services import prompts as P

BRIEF = P.builtin_dir() / "agent_brief.md"


def _report_section() -> str:
    tmpl = P.Template("agent_brief", BRIEF.read_text(), "shipped", BRIEF)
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
        "verdict: landed\n"
        "item T1\n"
        "gate research passed\n"
        "blockers: none\n"
        "pointer: tests/test.py"
    )
    assert lint(report) == []
