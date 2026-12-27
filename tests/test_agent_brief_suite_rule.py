"""B35539e4ce2: the lane brief gave two rules for the full suite. Its template ordered "run the
full suite at most once, right before merge" while the project's own section further down said
the merge queue runs it, and a lane could not tell which one held."""

from __future__ import annotations

import re

from conftest import run_cli

PROJECT_RULE = "The full suite runs in the merge queue, on cadence and at phase end."


def _tests_section(repo, extra: str) -> tuple[str, str]:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "work")
    if extra:
        assert run_cli(repo, "config", "session.agent_brief_extra", extra)[0] == 0
    code, out, err = run_cli(repo, "brief", "--for-agent", "lane-a", "T1")
    assert code == 0, err
    section = out.split("## Tests", 1)[1].split("\n## ", 1)[0]
    return out, " ".join(section.split())


def test_the_template_rule_yields_to_the_projects_rule(repo):
    out, tests = _tests_section(repo, PROJECT_RULE)
    assert PROJECT_RULE in out
    assert not re.search(r"(^|\. )Run the full suite", tests), "an unconditional order"
    assert "This project" in tests and "decisions" in tests, "it names what overrides it"
    assert "do not run it" in tests


def test_with_no_project_rule_the_lane_still_runs_it_once_before_merge(repo):
    _out, tests = _tests_section(repo, "")
    assert "at most once, right before merge" in tests
    assert "never start a second full run" in tests
