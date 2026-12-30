"""B-multi-gate-force-approval-lost-on-second-gate: `ddflow review --gate rubber_duck,standards
--force --approval request` filed one approval, for the first gate alone. The two gates have other
reviewers, so each gets a review of its own, and the second was refused after the first had run."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import commit
from helpers import git as _git
from test_empty_delta_forced_approval import _answer_force_request

import ddflow.api.review as api
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

BOTH = "rubber_duck,standards"
GOOD = "echo 'STATUS: NO FINDINGS'\n"
DEAD = "echo 'connection refused' >&2\nexit 1\n"


def _reviewer(tmp_path: Path, name: str, does: str = GOOD) -> Path:
    cli = tmp_path / name
    cli.write_text(f"#!/bin/sh\ncat > /dev/null\necho call >> '{tmp_path}/{name}.calls'\n{does}")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    return cli


def _calls(tmp_path: Path) -> list[int]:
    logs = [tmp_path / f"{n}.calls" for n in ("duck", "std")]
    return [len(p.read_text().splitlines()) if p.exists() else 0 for p in logs]


@pytest.fixture
def capped(repo, tmp_path, monkeypatch):
    """T1 with one review of each gate, which is the whole budget, and a new commit since."""
    monkeypatch.setenv("DDFLOW_REVIEW_DELTA_DEFAULT", "0")
    installed_project(repo)
    table = '[[reviewer]]\nname = "{0}"\nkind = "command"\ncommand = "{1}"\nmodel = "gemini-2.5-pro"\nhedge = 1\ngates = ["{2}"]\n'
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n[review]\nmax_rounds = 1\n"
        + table.format("duck", _reviewer(tmp_path, "duck"), "rubber_duck")
        + table.format("std", _reviewer(tmp_path, "std"), "standards")
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, {"x.py": "x = 1\n"}, "work")
    assert _review(repo, force=False).exit == 0
    commit(repo, {"x.py": "x = 2\n"}, "more")
    assert _calls(tmp_path) == [1, 1]
    return repo


def _review(repo, approval: str = "", gate: str = BOTH, force: bool = True):
    return api.review(
        repo, gate=gate, item="T1", branch="feat", force=force, reason="one more",
        approval=approval, agent="bot",
    )  # fmt: skip


def _ask(repo, ask_id: str) -> dict:
    return asks_of(fold(EventLog(repo, "probe").read_all(), strict=False))[ask_id]


def test_one_approval_covers_a_round_of_each_gate_it_was_asked_for(capped, tmp_path):
    asked = _review(capped, "request")
    assert asked.exit == 3 and _calls(tmp_path) == [1, 1]
    ask_id = _answer_force_request(capped, asked)
    assert "rubber_duck,standards" in _ask(capped, ask_id)["canon"], "the operator reads both"
    out = _review(capped, ask_id)
    assert out.exit == 0, out.reason
    assert _calls(tmp_path) == [2, 2] and _ask(capped, ask_id)["used"] == 1
    again = _review(capped, ask_id)
    assert again.exit == 3 and "request a new approval" in again.reason, again.reason
    assert _calls(tmp_path) == [2, 2], "one round of each, no more"


@pytest.mark.parametrize("dead", ["duck", "std"])
def test_a_gate_without_a_reply_does_not_give_back_what_the_other_used(capped, tmp_path, dead):
    ask_id = _answer_force_request(capped, _review(capped, "request"))
    _reviewer(tmp_path, dead, DEAD)
    _review(capped, ask_id)
    assert _ask(capped, ask_id)["used"] == 1 and min(_calls(tmp_path)) >= 2


def test_it_is_given_back_when_no_gate_got_a_reply(capped, tmp_path):
    ask_id = _answer_force_request(capped, _review(capped, "request"))
    for name in ("duck", "std"):
        _reviewer(tmp_path, name, DEAD)
    assert _review(capped, ask_id).data["outcome"] == "unavailable"
    assert _ask(capped, ask_id)["used"] == 0
    for name in ("duck", "std"):
        _reviewer(tmp_path, name)
    assert _review(capped, ask_id).exit == 0, "the same approval, one real round of each"
    assert _ask(capped, ask_id)["used"] == 1


def test_an_approval_of_one_gate_buys_no_round_of_another(capped, tmp_path):
    ask_id = _answer_force_request(capped, _review(capped, "request", gate="rubber_duck"))
    assert _review(capped, ask_id, gate="standards").exit == 3
    out = _review(capped, ask_id)
    assert out.data["by_gate"]["standards"]["outcome"] == "", out.data
    assert out.exit == 3 and _calls(tmp_path)[1] == 1


def test_an_approval_of_both_is_not_spent_on_one_alone(capped, tmp_path):
    ask_id = _answer_force_request(capped, _review(capped, "request"))
    for gate in BOTH.split(","):
        assert _review(capped, ask_id, gate=gate).exit == 3
    assert _ask(capped, ask_id)["used"] == 0 and _calls(tmp_path) == [1, 1]


def test_a_gate_with_rounds_left_is_not_in_the_request(capped, tmp_path):
    cfg = capped / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text().replace("max_rounds = 1", "max_rounds = 2"))
    assert _review(capped, gate="standards", force=False).exit == 0
    commit(capped, {"x.py": "x = 3\n"}, "again")
    ask_id = _answer_force_request(capped, _review(capped, "request"))
    assert "rubber_duck" not in _ask(capped, ask_id)["canon"]
    assert _review(capped, ask_id).exit == 0 and _calls(tmp_path) == [2, 3]
