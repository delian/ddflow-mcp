"""D-typed-results-do-not-count (B-hand-partial-lands-over-checks): a ci or unit_tests result an
agent types does not count at `ddflow merge`, and only a new run clears a failed one."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli
from test_merge_unrun_checks import (  # noqa: F401 -- the fixture is autouse, by import
    _approved,
    _landed,
    _merge,
    _record,
    _setup,
    _the_shipped_default,
)

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _type(repo, gate: str, outcome: str, *more: str) -> None:
    """The agent's own words, through `ddflow gate record`."""
    code, out, err = run_cli(
        repo, "gate", "record", "T1", gate, "--outcome", outcome, "--reason", "host was busy",
        "--evidence", "4290 passed, 1 failed", *more, agent="bot",
    )  # fmt: skip
    assert code == 0, out + err


@pytest.mark.parametrize("gate", ["ci", "unit_tests"])
@pytest.mark.parametrize("more", [(), ("--command", "pytest -q", "--exit-code", "0")])
def test_a_typed_partial_is_no_result(repo, gate, more):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="passed")
    _type(repo, gate, "partial", *more)
    code, said = _merge(repo)
    assert code == 3 and f"{gate} partial, typed by hand" in said, said
    assert f"ddflow gate run T1 {gate}" in said and not _landed(repo), said


def test_a_runs_partial_that_awaits_the_scheduled_suite_still_lands(repo):
    _setup(repo)
    _record(repo, ci="partial", unit_tests="partial")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_an_approval_lands_a_typed_partial_that_hides_no_failure(repo):
    _setup(repo)
    _record(repo, ci="passed")
    _type(repo, "unit_tests", "partial")
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


@pytest.mark.parametrize("typed", [["unavailable"], ["partial"], ["partial", "unavailable"]])
def test_a_typed_result_over_a_failed_ci_opens_no_way_past_it(repo, typed):
    """The operator's rule: nothing overrides a failed ci. Typing `unavailable` over it did."""
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    for outcome in typed:
        _type(repo, "ci", outcome)
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "ci failed, and was then recorded" in said, said
        assert "no approval lands it" in said, said
    code, out, err = run_cli(repo, "merge", "T1", "--force")  # nor does a person's --force
    assert code == 3 and "no approval lands it" in out + err, out + err
    assert list(asks_of(fold(EventLog(repo).read_all(), strict=False))) == [ask]
    assert not _landed(repo)


@pytest.mark.parametrize("times", [1, 3])
def test_a_run_that_could_not_judge_the_code_clears_no_failure(repo, times):
    """The coordinator, 2026-12-31: a failed ci could be got past by a run that never judged it."""
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    for _ in range(times):
        _record(repo, ci="unavailable")
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "the run after it could not judge the code" in said, said
        # never a dead end: run it again, and what to do when it cannot run at all
        assert "`ddflow gate run T1 ci` again" in said and "no approval lands it" in said, said
        assert "`ddflow gate status T1` has the reason" in said and "the operator" in said, said
    assert not _landed(repo)


def test_an_unavailable_ci_that_hides_no_failure_keeps_its_approval_route(repo):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="passed")
    _record(repo, ci="unavailable")
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


def test_it_holds_with_the_setting_off(repo):
    """`[merge].checks = []` turns the check for a result off, not the rule about a failed ci."""
    _setup(repo, merge="checks = []")
    _record(repo, ci="failed", unit_tests="passed")
    _type(repo, "ci", "unavailable")
    code, said = _merge(repo)
    assert code == 3 and "ci failed" in said and not _landed(repo), said


@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_a_new_run_clears_the_failure(repo, outcome):
    _setup(repo)
    _record(repo, ci="failed", unit_tests="passed")
    _type(repo, "ci", "unavailable")
    _record(repo, ci=outcome)
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_a_typed_result_over_a_failed_unit_tests_says_what_it_hides(repo):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="failed")
    _type(repo, "unit_tests", "partial")
    code, said = _merge(repo)
    assert code == 3 and "unit_tests failed, and was then recorded partial by hand" in said, said
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0, said
    (forced,) = [e for e in EventLog(repo).read_all() if e.kind == "merge.forced"]
    assert "unit_tests=failed" in json.dumps(forced.data["unmet_gates"])


# -- a typed pass, whoever types it (Qb502cfa96b: the operator's answer has no exception) ---------

PERSON, AGENT = "", "bot"


def _no_command(repo, gate: str) -> None:
    """Nothing can run ``gate`` in this project."""
    (repo / ".ddflow" / "gates.toml").write_text(f"[gate.{gate}]\ncommand = ''\n")


def _type_a_pass(repo, gate: str, who: str) -> tuple[int, str]:
    code, out, err = run_cli(
        repo, "gate", "record", "T1", gate, "--outcome", "passed", "--evidence", "I ran it",
        "--command", "pytest -q", "--exit-code", "0", agent=who,
    )  # fmt: skip
    return code, out + err


@pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "agent"])
@pytest.mark.parametrize(
    ("gate", "before"), [("ci", "failed"), ("ci", ""), ("unit_tests", "failed"), ("unit_tests", "")]
)
def test_a_typed_pass_lands_nothing(repo, gate, before, who):
    _setup(repo)
    _record(repo, **{"unit_tests" if gate == "ci" else "ci": "passed"})
    if before:
        _record(repo, **{gate: before})
    code, said = _type_a_pass(repo, gate, who)
    assert code == (3 if who else 0), said  # an agent may not even type it
    code, said = _merge(repo)
    assert code == 3 and not _landed(repo), said
    if not who:
        seen = "failed, and was then recorded passed by hand" if before else "passed, typed by hand"
        assert f"{gate} {seen}" in said, said


@pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "agent"])
def test_nothing_typed_lets_an_approval_past_a_failed_ci(repo, who):
    """Not in a project where the gate has no command either: there an agent may type the pass."""
    _setup(repo)
    _no_command(repo, "ci")
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    code, said = _type_a_pass(repo, "ci", who)
    assert code == 0, said
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "ci failed, and was then recorded passed by hand" in said, said
        assert "no approval lands it" in said and "set `[gate.ci].command`" in said, said
    code, out, err = run_cli(repo, "merge", "T1", "--force")
    assert code == 3 and "no approval lands it" in out + err, out + err
    assert not _landed(repo)


@pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "agent"])
@pytest.mark.parametrize("before", ["", "failed"])
def test_a_check_without_a_command_names_three_ways_out(repo, who, before):
    """Nothing can run it, and a typed pass counts there as little as anywhere."""
    _setup(repo)
    _no_command(repo, "unit_tests")
    _record(repo, ci="passed")
    if before:
        _record(repo, unit_tests=before)
    code, said = _type_a_pass(repo, "unit_tests", who)
    assert code == 0, said
    code, said = _merge(repo)
    assert code == 3 and "unit_tests has no command, so nothing can run it" in said, said
    for way in ("set `[gate.unit_tests].command`", "out of [merge].checks", "ask for an approval"):
        assert way in said, said
    assert "gate run T1 unit_tests" not in said, "no advice that cannot work"
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


def test_the_other_two_ways_out_work(repo):
    _setup(repo)
    _no_command(repo, "unit_tests")
    _record(repo, ci="passed")
    assert _type_a_pass(repo, "unit_tests", PERSON)[0] == 0 and _merge(repo)[0] == 3
    assert run_cli(repo, "config", "merge.checks", '["ci"]')[0] == 0
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_a_new_run_answers_after_a_typed_pass(repo):
    _setup(repo)
    _record(repo, ci="failed", unit_tests="passed")
    assert _type_a_pass(repo, "ci", PERSON)[0] == 0 and _merge(repo)[0] == 3
    _record(repo, ci="passed")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


@pytest.mark.parametrize(
    "of_a_run",
    ["ran_in", "ran_by", "scope", "covered_by", "cache_key", "ci_run", "command_digest", "elapsed_s"],
)  # fmt: skip
def test_a_run_of_any_version_is_known_as_one(of_a_run):
    from types import SimpleNamespace as NS

    from ddflow.services.gates import typed_by_hand

    typed = {"note": "x", "command": "pytest", "exit": 0, "tree_sha": "t", "unmeasured": ["y"]}
    assert typed_by_hand(NS(evidence=typed)) and typed_by_hand(NS(evidence=None))
    assert not typed_by_hand(NS(evidence={**typed, of_a_run: 1.5}))


def test_no_flag_of_gate_record_makes_a_typed_result_look_like_a_run(repo, tmp_path):
    """Every flag at once: the record still reads as typed."""
    from ddflow.services.gates import typed_by_hand

    _setup(repo)
    log = tmp_path / "out.txt"
    log.write_text("1 passed in 2.0s\n")
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "unit_tests", "--outcome", "passed", "--evidence",
        "ran_in elapsed_s", "--command", "pytest -q", "--exit-code", "0", "--model", "m",
        "--output-file", str(log), "--reason", "scope",
    )  # fmt: skip
    assert code == 0, out + err
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["unit_tests"]
    assert typed_by_hand(rec), rec.evidence


@pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "agent"])
def test_a_check_that_was_skipped_gave_no_result(repo, who):
    """An agent could skip a ci that never ran, with a reason, and land the item."""
    _setup(repo)
    _record(repo, unit_tests="passed")
    code, out, err = run_cli(repo, "gate", "skip", "T1", "ci", "--reason", "busy", agent=who)
    assert code == 0, out + err
    code, said = _merge(repo)
    assert code == 3 and "ci skipped, so it gave no result" in said and not _landed(repo), said
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


def test_a_record_that_claims_an_approval_changes_nothing(repo):
    """No approval is for skipping a check, so one named in the record is no more than a word."""
    _setup(repo)
    _record(repo, unit_tests="passed")
    data = {"gate": "ci", "by": "bot", "reason": "busy", "evidence": {"approval": {"ask": "Q1"}}}
    EventLog(repo, "bot").append("gate.skipped", "T1", data)
    code, said = _merge(repo)
    assert code == 3 and "ci skipped" in said and not _landed(repo), said
