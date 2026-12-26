"""A failed `standards` review is a failed review like any other (B71a2c96488): an agent's skip over
it is the operator's override, and an approval is requested only where the act needs one.

`standards` names no `reviewer` in its definition; roborev reviews it and the outcome is recorded by
hand. The skip looked at the definition alone, so an agent skipped a failed review unasked."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli
from test_approvals_gate_skip import _a_person, _approve, _refusal_id, _state  # noqa: F401

from ddflow.core.handlers.asks import asks_of

VERB = "gate.skip.failed_review"


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    _record(repo, "standards", "failed")
    return repo


def _record(repo, gate, outcome, *more, agent=""):
    args = ("--outcome", outcome, "--reason", "what roborev said", *more)
    got = run_cli(repo, "gate", "record", "T1", gate, *args, agent=agent)
    assert got[0] == 0, got
    return got


def _skip(repo, *more, agent="bot", gate="standards"):
    return run_cli(repo, "gate", "skip", "T1", gate, "--reason", "the tool", *more, agent=agent)


def _request(repo, gate, item="T1"):
    args = (VERB, "--item", item, "--target", gate, "--reason", "needed")
    return run_cli(repo, "--json", "approvals", "request", *args, agent="bot")


def _outcome(repo, gate="standards"):
    return _state(repo).items["T1"].gate_outcome(gate)


def test_an_agent_may_not_skip_a_failed_standards_review_by_itself(proj):
    code, out, err = _skip(proj)
    assert code == 3 and "operator's" in err, (out, err)
    assert _outcome(proj) == "failed"
    ask = _refusal_id(err)
    assert asks_of(_state(proj))[ask]["verb"] == VERB
    assert "roborev" in err and "ddflow review T1 --gate standards" not in err, err


def test_recording_the_outcome_skipped_is_the_same_skip(proj):
    args = ("--outcome", "skipped", "--reason", "the tool")
    code, _out, err = run_cli(proj, "gate", "record", "T1", "standards", *args, agent="bot")
    assert code == 3 and _outcome(proj) == "failed", err


def test_the_operators_approval_of_it_can_be_spent(proj):
    code, out, err = _request(proj, "standards")
    assert code == 0, err
    ask = json.loads(out)["id"]
    _approve(proj, ask)
    code, out, err = _skip(proj, "--approval", ask)
    assert code == 0, (out, err)
    assert _outcome(proj) == "skipped" and asks_of(_state(proj))[ask]["used"] == 1


def test_a_person_skips_it_and_is_told_that_it_is_an_override(proj):
    code, out, err = _skip(proj, agent="")
    assert code == 0 and _outcome(proj) == "skipped", (out, err)
    assert "operator's own override" in out + err


def test_a_review_that_passes_after_the_fix_is_recorded_without_approval(proj):
    _record(proj, "standards", "passed", "--reviewer-model", "gemini-3-pro", agent="bot")
    assert _outcome(proj) == "passed"


@pytest.mark.parametrize("gate", ["standards", "critic"])
def test_a_required_review_that_failed_is_the_operators_to_set_aside_too(proj, gate):
    """[gates].required makes a failed TEST gate unskippable for everyone; a failed review stays
    the operator's to waive, which is what the refusal of merge tells them to do."""
    assert run_cli(proj, "config", "gates.required", f'["{gate}"]')[0] == 0
    _record(proj, gate, "failed")
    code, _out, err = _skip(proj, gate=gate)
    assert code == 3 and "operator's" in err and "not skippable" not in err, err
    ask = _refusal_id(err)
    _approve(proj, ask)
    assert _skip(proj, "--approval", ask, gate=gate)[0] == 0 and _outcome(proj, gate) == "skipped"


def test_a_required_test_gate_that_failed_stays_unskippable(proj):
    _record(proj, "unit_tests", "failed")
    for agent in ("bot", ""):
        code, _out, err = _skip(proj, gate="unit_tests", agent=agent)
        assert code == 3 and "not skippable" in err, err


def test_a_standards_gate_that_never_failed_is_skipped_as_before(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    _record(repo, "standards", "unavailable")
    assert _skip(repo)[0] == 0 and _outcome(repo) == "skipped"


@pytest.mark.parametrize("gate", ["standards", "critic"])
def test_an_outage_recorded_over_the_failure_does_not_free_the_skip(proj, gate):
    """failed, then unavailable, then skipped: the verdict was never answered."""
    _record(proj, gate, "failed")
    _record(proj, gate, "unavailable", agent="bot")
    code, _out, err = _skip(proj, gate=gate)
    assert code == 3 and "operator's" in err, err
    code, out, err = _request(proj, gate)
    assert code == 0, err
    ask = json.loads(out)["id"]
    _approve(proj, ask)
    assert _skip(proj, "--approval", ask, gate=gate)[0] == 0 and _outcome(proj, gate) == "skipped"


@pytest.mark.parametrize(
    "gate,outcome,word",
    [
        ("critic", "passed", "reads passed"),
        ("rubber_duck", "", "reads not run"),
        ("bug_hunt", "failed", "is no review gate"),
        ("unit_tests", "failed", "is no review gate"),
    ],
)
def test_a_request_whose_approval_could_not_be_spent_is_refused(proj, gate, outcome, word):
    if outcome:
        more = ("--reviewer-model", "gemini-3-pro") if outcome == "passed" else ()
        _record(proj, gate, outcome, *more)
    code, out, err = _request(proj, gate)
    assert code == 3 and word in out + err and "no request was filed" in out + err, (out, err)
    assert "fix it and run it again" in out + err, (out, err)  # a required gate has no skip
    assert not asks_of(_state(proj))


@pytest.mark.parametrize(
    "gate,reviewer,needed",
    [
        ("own_check", "", False),
        ("own_review", "different_family", True),
        ("bug_hunt", "same_family_ok", True),
    ],
)
def test_the_projects_own_definition_says_what_a_review_is(proj, gate, reviewer, needed):
    """The request and the skip judge a gate alike, also one the project defines or changes."""
    gates = proj / ".ddflow" / "gates.toml"
    named = f'reviewer = "{reviewer}"\n' if reviewer else ""
    gates.write_text(f'[gate.{gate}]\ntitle = "own"\n{named}')
    _record(proj, gate, "failed")
    assert _request(proj, gate)[0] == (0 if needed else 3)
    assert _skip(proj, gate=gate)[0] == (3 if needed else 0)
