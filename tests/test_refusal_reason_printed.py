"""The three faults of the closing report that the audit of trial 6 found (B09ed89fe34), each through
modules that were there before the fix, so that the tests also run on the code without it."""

from __future__ import annotations

from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.api.report import item_report
from ddflow.infra.log import EventLog
from ddflow.services import refusals as RF

LANE = "lane-a"


@pytest.fixture
def repo(tmp_path) -> Path:
    where = installed_project(tmp_path / "p", ["task", "add", "T1", "--title", "one"])
    assert run_cli(where, "claim", "T1", "--no-worktree", agent=LANE)[0] == 0
    return where


def _report(repo: Path) -> str:
    return item_report(repo, item="T1").data["text"]


def test_the_reason_of_a_refusal_that_is_printed_as_the_answer_is_kept(repo):
    """`ddflow job run` says why on stdout; the closing report had an empty reason."""
    code, out, err = run_cli(repo, "job", "run", "T1", "true", agent="lane-b")
    assert code == 3 and "held by lane-a" in out and "held by" not in err
    (row,) = RF.store(repo).read().rows
    assert "held by lane-a" in row.reason


def test_a_refusal_names_the_guard_that_gave_it(repo):
    note = {
        "text": "Refused `pytest` (forbidden: pytest)",
        "source": "forbidden-command:lane-plugin",
    }
    EventLog(repo, LANE).append("session.note", "s1", note)
    text = _report(repo)
    assert "refused by the lane's plugin: Refused `pytest`" in text
    assert "the forbidden-commands hook: Refused" not in text


def test_a_reviewer_that_is_not_signed_in_is_under_not_done(repo):
    evidence = {"review_unanswered": [{"reviewer": "gemini", "reason": "not signed in"}]}
    gate = {"gate": "standards", "by": LANE, "evidence": evidence, "reason": ""}
    EventLog(repo, LANE).append("gate.passed", "T1", gate)
    not_done = _report(repo).partition("\n## Not done\n")[2].partition("\n## ")[0]
    assert "reviewer gemini gave no answer (not signed in)" in not_done
