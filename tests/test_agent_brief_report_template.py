"""What the launch brief says about the closing report: ddflow writes it, the lane does not
(RP-brief-no-own-report; operator, 2026-12-29: "ddflow writes the report").

A lane's own report left out its failed rounds and refused commands, so the brief no longer asks for
gate outcomes or a verdict. It asks for what no record holds: file what you saw, before you end."""

from __future__ import annotations

import re

from ddflow.services import agent_brief as AB
from ddflow.services import prompts as P
from ddflow.services.spawn import resume

BRIEF = P.builtin_dir() / "agent_brief.md"


def _sections() -> list[tuple[str, str]]:
    tmpl = P.Template("agent_brief", BRIEF.read_text(encoding="utf-8"), "shipped", BRIEF)
    return list(AB.split(tmpl.text))


def _report_section() -> str:
    return dict(_sections())["report"]


def test_the_brief_says_that_ddflow_writes_the_report_and_the_lane_does_not():
    sec = _report_section()
    assert "ddflow writes the closing report" in sec and "Do not write one" in sec
    assert "`ddflow report {{ item }}`" in sec, "where it is"


def test_nothing_in_the_brief_asks_for_a_report_in_a_form():
    """Neither the old form nor its parts: each of them is in the records."""
    text = "\n".join(body for _name, body in _sections())
    for old in (
        "fixed form",
        "6 lines",
        "condense",
        "--brief",
        "verdict,",
        "gate outcomes, blockers",
    ):
        assert old not in text, f"the brief still asks for {old!r}"
    asks = re.findall(r"[^.]*\b(?:end your run|end) with (?:the|a|your) report[^.]*", text, re.I)
    assert asks == []


def test_what_no_record_holds_is_filed_before_the_end():
    """The duty to file is as strong as it was: every one, first, or matched to a record."""
    sec = _report_section()
    before, _, after = sec.partition(
        "BEFORE you end, file every defect (ddflow's or the project's)"
    )
    assert "No record holds" in before
    for what in (
        "refusal",
        "surprise",
        "caveat",
        "as a bug or a task",
        "match it to one",
    ):
        assert what in after.partition("Then end")[0], what
    assert "Every ddflow defect or gap you notice becomes a bug" in dict(_sections())["filing"]


def test_the_lanes_own_words_are_only_what_ddflow_cannot_know_and_count_as_unchecked():
    end = _report_section().partition("Then end")[2]
    assert "only what ddflow cannot know" in end and "unchecked" in end
    assert "wake-up" in end


def test_a_lane_that_is_resumed_is_not_asked_for_a_report_either():
    assert "report what you did" not in resume.DEFAULT_TASK
    assert "Finish the item" in resume.DEFAULT_TASK and "File what you saw" in resume.DEFAULT_TASK


def test_the_report_section_is_the_last_of_the_brief():
    """It is the last thing the agent reads."""
    assert _sections()[-1][0] == "report"


def test_the_report_section_fits_the_launch_brief_budget():
    """It and the whole shipped brief stay inside the launch brief's cap
    (`[session].agent_brief_max_chars`, 9,000 by default)."""
    from ddflow.config import Config

    report = _report_section()
    assert len(report) <= 700, f"the report section grew to {len(report)} chars"
    assert sum(len(b) for _, b in _sections()) <= Config().session.agent_brief_max_chars
