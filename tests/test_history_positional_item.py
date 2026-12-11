"""Bf1647f02ae: `history ITEM` aliases `history --item ITEM` on the CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.infra.log import EventLog


def _seed_history(repo: Path) -> None:
    run_cli(repo, "init")
    EventLog(repo, "fixture").append("task.added", "T1", {"title": "one"})
    EventLog(repo, "fixture").append("task.added", "T2", {"title": "two"})


def _assert_one_t1_event(output: str) -> None:
    events = json.loads(output)["events"]
    assert len(events) == 1
    assert events[0]["subject"] == "T1"


def test_history_positional_item_matches_item_option_bf1647f02ae(repo):
    _seed_history(repo)

    positional_code, positional_out, positional_err = run_cli(repo, "--json", "history", "T1")
    option_code, option_out, option_err = run_cli(repo, "--json", "history", "--item", "T1")

    assert (positional_code, option_code) == (0, 0), positional_err + option_err
    _assert_one_t1_event(positional_out)
    assert json.loads(positional_out) == json.loads(option_out)


def test_history_positional_and_matching_item_option_are_equivalent(repo):
    _seed_history(repo)

    both_code, both_out, both_err = run_cli(repo, "--json", "history", "T1", "--item", "T1")
    option_code, option_out, option_err = run_cli(repo, "--json", "history", "--item", "T1")

    assert (both_code, option_code) == (0, 0), both_err + option_err
    _assert_one_t1_event(both_out)
    assert json.loads(both_out) == json.loads(option_out)


def test_history_refuses_different_positional_and_item_option(repo):
    _seed_history(repo)

    code, out, err = run_cli(repo, "history", "T1", "--item", "T2")

    assert code == 1
    assert out == ""
    assert "two different item ids" in err
    assert "'T1'" in err and "'T2'" in err
