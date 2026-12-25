"""A standards pass with no reviewer family is partial, not passed (GR-standards-needs-reviewer-family).

RES-probe-port showed `standards passed by impl-resources, no reviewer family recorded`: a self
pass typed by an agent. The independence rule needs a reviewer identity; without one the gate
is recorded `partial`, so status shows it and merge refuses it until the pass names its reviewer or the operator skips the gate.
"""

from __future__ import annotations

import json

from conftest import run_cli


def _item(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    return "T1"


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


def test_completion_still_wants_an_independent_reviewer_until_one_is_named(repo):
    """standards is not a `required` gate by default, so the refusal merge gives is the
    reviewer-independence rule: a bare standards pass names no reviewer and satisfies none."""
    _item(repo)
    run_cli(repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "x")
    code, out, err = run_cli(repo, "complete", "T1", "--check", "--model", "claude-opus-5")
    assert code != 0 and "reviewer independence not satisfied" in out + err, (code, out, err)
    run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "x",
        "--reviewer-model", "gemini-2.5-pro",
    )  # fmt: skip
    _c, out2, err2 = run_cli(repo, "complete", "T1", "--check", "--model", "claude-opus-5")
    assert "independence" not in out2 + err2, out2 + err2


def test_a_bare_pass_that_settles_a_reviewed_round_keeps_the_reviewer_and_stays_passed(repo):
    _item(repo)
    run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "partial", "--reason", "found 1", "--evidence", "found 1",
        "--reviewer-model", "gemini-2.5-pro",
    )  # fmt: skip
    run_cli(repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "fixed")
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["standards"]["outcome"] == "passed", show["gates"]["standards"]


def test_an_unavailable_attempt_does_not_lend_its_reviewer_to_a_later_bare_pass(repo):
    _item(repo)
    run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "unavailable", "--reason", "down",
        "--reviewer-model", "gemini-2.5-pro",
    )  # fmt: skip
    run_cli(repo, "gate", "record", "T1", "standards", "--outcome", "passed", "--evidence", "x")
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"]["standards"]["outcome"] == "partial", show["gates"]["standards"]


def test_a_passing_standards_command_gate_is_partial_too(repo):
    _item(repo)
    (repo / ".ddflow" / "gates.toml").write_text(
        '[gate.standards]\ncommand = "echo clean"\ncwd = "repo"\n'
    )
    run_cli(repo, "claim", "T1", "--no-worktree")
    _code, out, err = run_cli(repo, "gate", "run", "T1", "standards")
    show = json.loads(run_cli(repo, "--json", "show", "T1")[1])
    assert show["gates"].get("standards", {}).get("outcome") == "partial", (out, err, show["gates"])


def test_the_suites_own_environment_holds_for_an_agents_command(repo):
    """B9cca7478fe: tests/conftest.py turned this check off with a variable, which an agent's
    command ignores with a warning on stderr: every test that compares an agent's output failed.
    The suite may set only what an agent's command accepts too."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "--explain", agent="a1")
    assert code == 0, out + err
    assert "is ignored: " not in err, err
