"""`ddflow show` reads a decision, lesson or memory id instead of saying "no such item or bug"
(B5781cde177).

`ddflow show D-x` answered "no such item or bug" for a recorded decision that `ddflow decision
show` finds. Show now answers every record kind it can name: the record itself (`--json`, MCP),
its kind, title and text, and the command that has it whole.
"""

from __future__ import annotations

import json

from conftest import run_cli


def _decided(repo):
    run_cli(repo, "init")
    code, _o, err = run_cli(
        repo, "decision", "add", "--id", "D-x", "--title", "Pick x",
        "--decision", "Use x everywhere.", "--context", "Why.", "--new",
    )  # fmt: skip
    assert code == 0, err


def test_show_prints_a_recorded_decision(repo):
    _decided(repo)
    code, out, err = run_cli(repo, "show", "D-x")
    assert code == 0, out + err
    assert "D-x" in out and "decision" in out and "Pick x" in out and "Use x everywhere." in out
    assert "ddflow decision show D-x" in out  # the command that has it whole


def test_show_json_is_the_decision_record(repo):
    _decided(repo)
    code, out, err = run_cli(repo, "--json", "show", "D-x")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["id"] == "D-x" and body["kind"] == "decision" and body["title"] == "Pick x"


def test_show_prints_a_lesson(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(
        repo, "lesson", "add", "--id", "L-x", "--title", "Check the lock first",
        "--rule", "Read the lock before writing.", "--why", "Two writers raced.",
    )  # fmt: skip
    assert code == 0, out + err
    code, out, err = run_cli(repo, "show", "L-x")
    assert code == 0, out + err
    assert "L-x" in out and "lesson" in out and "Check the lock first" in out


def test_an_unknown_id_is_still_refused(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "show", "NOPE-1")
    assert code == 1 and "no such" in out + err
