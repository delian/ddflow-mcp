"""`ddflow show` reads a decision, lesson, memory or project-rule id instead of saying "no such
item or bug" (B5781cde177).

`ddflow show D-x` answered "no such item or bug" for a recorded decision that `ddflow decision
show` finds. Show now answers those record kinds too: the record itself (`--json`, MCP), its kind,
title and text, and the command that has it whole.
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
    assert "D-x [decision] Pick x" in out and "Use x everywhere." in out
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
    assert "L-x [lesson] Check the lock first" in out


def test_an_unknown_id_is_still_refused(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "show", "NOPE-1")
    assert code == 1 and "no such" in out + err


def test_show_prints_a_project_rule(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(
        repo, "rule", "add", "--id", "r-x", "--title", "Keep it small", "--content", "Small files.",
        "--new",
    )  # fmt: skip
    assert code == 0, out + err
    code, out, err = run_cli(repo, "show", "r-x")
    assert code == 0, out + err
    assert "r-x [rule] Keep it small" in out and "ddflow rule show r-x" in out


def test_a_superseded_decision_says_so(repo):
    _decided(repo)
    code, out, err = run_cli(
        repo, "decision", "add", "--id", "D-y", "--title", "Pick y", "--decision", "Use y.",
        "--supersedes", "D-x", "--new",
    )  # fmt: skip
    assert code == 0, out + err
    _code, out, _err = run_cli(repo, "show", "D-x")
    assert "superseded by D-y" in out, out


def test_a_forgotten_memory_says_so(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "memory", "add", "--id", "M-old", "the old way")[0] == 0
    assert run_cli(repo, "memory", "forget", "M-old", "--reason", "stale")[0] == 0
    code, out, err = run_cli(repo, "show", "M-old")
    assert code == 0 and "M-old [memory]" in out and "FORGOTTEN: stale" in out, out + err


def test_an_unreadable_rule_is_not_called_missing(repo):
    run_cli(repo, "init")
    run_cli(
        repo, "rule", "add", "--id", "r-x", "--title", "Keep it small", "--content", "Small files.",
        "--new",
    )  # fmt: skip
    for f in (repo / ".ddflow").rglob("r-x*"):
        if f.is_file():
            f.write_text("{not valid")
    code, out, err = run_cli(repo, "show", "r-x")
    assert code == 1 and "could not be read" in out + err and "no such item" not in out + err


def test_a_corrected_decision_shows_its_corrections_and_history(repo):
    _decided(repo)
    for text in ("Pick x now", "Pick x today"):
        code, out, err = run_cli(
            repo, "correct", "D-x", "--field", "title", "--text", text, "--reason", "clearer",
        )  # fmt: skip
        assert code == 0, out + err
    _c, latest, _e = run_cli(repo, "show", "D-x")
    _c, every, _e = run_cli(repo, "show", "D-x", "--history")
    assert "Pick x today" in latest and "corrected title" in latest, latest
    assert "corrections (2):" in every, every


def test_the_json_record_carries_its_links_and_corrections(repo):
    _decided(repo)
    run_cli(repo, "decision", "add", "--id", "D-z", "--title", "Other", "--decision", "Z.", "--new")
    assert run_cli(repo, "link", "D-z", "--related", "D-x", "--reason", "same area")[0] == 0
    run_cli(
        repo, "correct", "D-x", "--field", "title", "--text", "Pick x now", "--reason", "clearer"
    )
    code, out, err = run_cli(repo, "--json", "show", "D-x")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["linked_from"] and body["corrections"], body
