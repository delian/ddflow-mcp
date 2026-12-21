"""A standards pass with no reviewer family is partial, not passed (GR-standards-needs-reviewer-family).

RES-probe-port showed `standards passed by impl-resources, no reviewer family recorded`: a self
pass typed by an agent. The independence rule needs a reviewer identity; without one the gate
is recorded `partial`, so status shows it and merge refuses it until the pass names its reviewer or the operator skips the gate.
"""

from __future__ import annotations

import json

import pytest
from conftest import run_cli


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER", "true")


def _item(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    return "T1"


def _outcome(repo, gate):
    code, out, err = run_cli(repo, "--json", "gate", "status", "T1")
    assert code == 0, err
    body = json.loads(out)
    return body, out


def test_a_standards_self_pass_is_recorded_partial_and_says_why(repo):
    _item(repo)
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "looks fine"
    )
    assert code == 0, out + err
    assert "partial" in out + err and "reviewer family" in out + err, out + err
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["standards"]["outcome"] == "partial", show["gates"]
    assert "partial" in run_cli(repo, "gate", "status", "T1")[1]


def test_a_standards_pass_naming_its_reviewer_stays_passed(repo):
    _item(repo)
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "ok",
        "--reviewer-model", "gemini-2.5-pro",
    )  # fmt: skip
    assert code == 0, out + err
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["standards"]["outcome"] == "passed", show["gates"]


def test_other_gates_and_other_outcomes_are_untouched(repo):
    _item(repo)
    run_cli(repo, "gate", "record", "T1", "dedupe", "--outcome", "passed", "--evidence", "x")
    run_cli(repo, "gate", "record", "T1", "standards", "--outcome", "unavailable", "--reason", "no")
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["dedupe"]["outcome"] == "passed"
    assert show["gates"]["standards"]["outcome"] == "unavailable"


def test_the_knob_turns_it_off(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER", "false")
    _item(repo)
    run_cli(repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "x")
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["standards"]["outcome"] == "passed"


def test_a_given_reason_keeps_the_downgrade_cause_too(repo):
    _item(repo)
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "standards",
        "--outcome",
        "passed",
        "--reason",
        "routine review",
        "--evidence",
        "x",
    )
    text = run_cli(repo, "gate", "status", "T1")[1] + run_cli(repo, "show", "T1")[1]
    assert "routine review" in text and "no reviewer family or tier recorded" in text, text
