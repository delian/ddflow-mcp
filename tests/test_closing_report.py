"""The closing report of a lane comes from the records, not from its model
(RP-closing-report-from-records; operator 2026-12-29: "ddflow writes the report").

Trials 3 to 5 failed on what the model left out: failed rounds before the pass, refused commands,
reviewers that did not answer, what was not verified. Each of them is asserted from the log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.api import lifecycle
from ddflow.api.report import item_report
from ddflow.infra.log import EventLog
from ddflow.services import refusals as RF
from ddflow.services import report as R
from ddflow.services.spawn import result as RS

LANE = "lane-a"


@pytest.fixture
def repo(tmp_path) -> Path:
    where = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "Widen the widget", "--globs", "a.py"]
    )
    assert lifecycle.claim(where, "T1", agent=LANE, no_worktree=True).exit == 0
    return where


def _gate(repo: Path, gate: str, outcome: str, reason: str = "", **evidence) -> None:
    data = {"gate": gate, "by": LANE, "evidence": evidence}
    EventLog(repo, LANE).append(f"gate.{outcome}", "T1", {**data, "reason": reason})


def _refused(repo: Path, command: str, who: str = LANE) -> None:
    text = f"Refused `{command}` (forbidden: {command.split()[1]})"
    note = {"text": text, "item": "", "source": "forbidden-command:claude"}
    EventLog(repo, who).append("session.note", "s1", note)


def _text(repo: Path, **kw) -> str:
    out = item_report(repo, item="T1", **kw)
    assert out.exit == 0, out.reason
    return out.data["text"]


def _data(repo: Path) -> dict:
    return item_report(repo, item="T1").data


# -- every outcome of a gate, in order ----------------------------------------


def test_a_gate_that_failed_before_it_passed_says_so(repo):
    """Trial 5: ci failed on the size ratchet first; the report told of the pass only."""
    _gate(repo, "ci", "failed", "tests/test_code_size_ratchet.py failed", command_digest="d")
    _gate(repo, "ci", "failed", "the lint step failed", command_digest="d")
    _gate(repo, "ci", "passed", command_digest="d")
    line = next(x for x in _text(repo).splitlines() if x.startswith("- ci: passed"))
    first, second = line.find("test_code_size_ratchet"), line.find("the lint step failed")
    assert 0 < first < second and "Before that: failed" in line
    row = next(g for g in _data(repo)["gates"] if g["gate"] == "ci")
    assert [h["outcome"] for h in row["history"]] == ["failed", "failed", "passed"]
    assert all(h["at"] for h in row["history"])


def test_a_gate_recorded_once_has_no_history_to_tell(repo):
    _gate(repo, "ci", "passed", command_digest="d")
    assert "before that" not in _text(repo).lower()


def test_equal_outcomes_in_a_row_are_told_once(repo):
    for outcome in ("passed", "passed", "passed", "failed", "passed"):
        _gate(repo, "ci", outcome, command_digest="d")
    assert "- ci: passed. Before that: passed (3 times); failed\n" in _text(repo)


def test_the_reviewers_of_the_failed_rounds_and_those_that_did_not_answer_are_named(repo):
    """Trial 4: two review gates failed in a delta round; grok-4.7 answered HTTP 403 in trial 5."""
    _gate(
        repo, "critic", "failed", "2 finding(s)", model="model-x", reviewed_head="abc1234def",
        review_degraded=[{"reviewer": "grok-4.7", "reason": "HTTP 403"}],
    )  # fmt: skip
    _gate(repo, "critic", "passed", model="model-y", reviewed_head="fff1234def")
    text = _text(repo)
    assert "failed (model-x on abc1234, 2 finding(s))" in text
    assert "critic: reviewer grok-4.7 gave no answer (HTTP 403)" in text


def test_a_long_history_is_cut_and_says_what_is_left_out(repo):
    for i in range(20):
        _gate(repo, "ci", "failed", f"reason-{i}.", command_digest="d")
    _gate(repo, "ci", "passed", command_digest="d")
    line = next(x for x in _text(repo).splitlines() if x.startswith("- ci: passed"))
    assert "reason-19." in line and "reason-0." not in line and "8 earlier: failed 8" in line
    row = next(g for g in _data(repo)["gates"] if g["gate"] == "ci")
    assert len(row["history"]) == 21, "the data is whole"


def test_the_brief_counts_the_failures_before_a_pass(repo):
    _gate(repo, "ci", "failed", "x", command_digest="d")
    _gate(repo, "ci", "passed", command_digest="d")
    _refused(repo, "git stash")
    text = _text(repo, brief=True)
    assert "failed before: ci 1" in text and "refused commands: 1" in text


# -- refused commands ---------------------------------------------------------


def test_every_refused_command_is_listed_and_equal_ones_are_counted(repo):
    for command in ("git stash", "git push origin", "git stash"):
        _refused(repo, command)
    _refused(repo, "git reset --hard", who="somebody-else")
    text = _text(repo)
    assert text.count("Refused `git stash`") == 1 and "(2 times)" in text
    assert "Refused `git push origin`" in text and "reset --hard" not in text


class _Kept(RF.Store):
    """A store of refusals in memory: what the wired one will be asked."""

    def __init__(self, *rows: RF.Refusal) -> None:
        self.rows = list(rows)

    def add(self, refusal: RF.Refusal) -> None:
        self.rows.append(refusal)

    def read(self) -> list[RF.Refusal]:
        return self.rows


def test_what_ddflow_refused_is_listed_from_the_one_store(repo, monkeypatch):
    start = min(e.ts for e in EventLog(repo, LANE).read_all() if e.kind == "lease.acquired")
    later = "2999-01-01T00:00:00Z"
    store = _Kept(
        RF.Refusal(later, LANE, "ddflow merge T1", "ci has not passed"),
        RF.Refusal(later, "somebody-else", "ddflow merge T9", "not yours"),
        RF.Refusal("2000-01-01T00:00:00Z", LANE, "ddflow claim T0", "before this item"),
    )
    monkeypatch.setattr(RF, "store", lambda _repo, _cfg: store)
    text = _text(repo)
    assert start < later and "Refused `ddflow merge T1`: ci has not passed" in text
    assert "T9" not in text and "T0" not in text
    assert "were not recorded" not in text


def test_a_log_that_never_kept_ddflows_refusals_says_so(repo):
    """'none' would be a claim: today only the forbidden-commands hook leaves a record."""
    assert "commands that ddflow itself refused were not recorded" in _text(repo)
    assert _data(repo)["filed"]["refusals_recorded"] is False


# -- approvals, matched bugs, what was not verified ---------------------------


def test_approvals_are_listed_also_those_a_standing_rule_gave(repo):
    log = EventLog(repo, LANE)
    for ask, who, spent in (("Q1", "policy:baseline_red_auto", True), ("Q2", "", False)):
        log.append(
            "ask.requested", ask,
            {"type": "approval", "verb": "approve.partial", "digest": "d", "text": "",
             "canon": json.dumps({"item": "T1", "target": "ci"}),
             "expires_at": "2999-01-01T00:00:00Z", "id": ask},
        )  # fmt: skip
        if who:
            answer = {"id": ask, "outcome": "approved", "by": who, "digest": "d", "policy": True}
            log.append("ask.answered", ask, answer)
        if spent:
            log.append("ask.consumed", ask, {"id": ask, "by": LANE, "digest": "d"})
    text = _text(repo)
    assert "approval Q1 (approve.partial ci): approved by policy:baseline_red_auto, spent" in text
    assert "approval Q2 (approve.partial ci): pending" in text


def test_a_bug_met_again_is_listed_as_matched(repo):
    log = EventLog(repo, "earlier")
    log.append("bug.found", "BOLD", {"summary": "an old defect"})
    out = run_cli(
        repo, "bug", "found", "--summary", "an old defect", "--duplicate-of", "BOLD", agent=LANE
    )
    assert out[0] == 0, out
    filed = _data(repo)["filed"]
    assert [m["id"] for m in filed["matched"]] == ["BOLD"]
    assert "BOLD (bug, matched" in _text(repo)


def test_what_did_not_run_and_what_no_record_can_tell_are_named(repo):
    _gate(repo, "unit_tests", "partial", "128 of 625 test files ran", command_digest="d")
    text = _text(repo)
    part = text[text.index("## Not done") :]
    assert "gate unit_tests: partial (128 of 625 test files ran)" in part
    assert "not known to the log: defects that were seen and not filed" in part


# -- it reaches the coordinator without the model -----------------------------


def _result(**kw) -> dict:
    events = [{"event": "settled", "fields": {"text": "All good, reviews were clean."}}]
    lane = {"id": LANE, "item": "T1", "state": "ended", "holder": LANE}
    return RS.build(lane, events, {"class": "ok"}, RS.Git(), {}, result_chars=4000, **kw)


def test_a_spawned_lanes_result_leads_with_ddflows_report(repo):
    _gate(repo, "ci", "failed", "the lint step failed", command_digest="d")
    text = RS.text(_result(report=_text(repo)))
    assert text.index("the lint step failed") < text.index("All good, reviews were clean.")
    assert "written by ddflow from the records" in text
    assert "the worker's own words, not checked" in text


def test_a_result_whose_report_could_not_be_built_says_so():
    assert "no report from the records: no item 'T1'" in RS.text(_result(report_why="no item 'T1'"))


def test_a_lane_that_stops_without_completing_leaves_its_report(repo):
    _gate(repo, "ci", "failed", "the lint step failed", command_digest="d")
    assert lifecycle.stop(repo, agent=LANE).exit == 0
    notes = [
        e.data["text"]
        for e in EventLog(repo, LANE).read_all()
        if e.kind == "session.note" and "final_report_run" in e.data
    ]
    assert len(notes) == 1 and "the lint step failed" in notes[0]


def test_the_report_is_built_from_the_log_alone(repo):
    """Nothing of it is asked of the lane: another clone reads the same."""
    _gate(repo, "ci", "failed", "x", command_digest="d")
    log, st, cfg = EventLog(repo, "reader"), None, None
    from ddflow.config import Config
    from ddflow.core.model import fold

    events = log.read_all()
    cfg, st = Config.load(repo), fold(events, strict=False)
    assert R.collect(repo, events, st, cfg, "T1")["item"]["agent"] == LANE
