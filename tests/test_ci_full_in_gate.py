"""`gate run ci --full` in a worktree of ddflow itself (B-gate-ci-full-pass-refused-in-ddflow-worktree): the
nested `ci run` is the branch's own ddflow, which may read the real project and write nothing in it. It
passed after two hours, went to record the whole-suite pass there and was refused: the gate read `failed`.
The gate, which runs the project's own ddflow, records it."""

from __future__ import annotations

import json
import sys

import lane_isolation_support as S
import pytest
from _cli_helpers import run_cli_here
from helpers import git, state
from test_ci_gate import _item_with_ci
from test_lane_code_isolation import _events

from ddflow.adapters import proc
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.api.gates import _suite_left as LEFT
from ddflow.infra.log import EventLog
from ddflow.services.ci_marker import parse_run, run_line

lane, made = S.lane, S.made  # the fixtures


def _nested(lane, *args: str, gate: str = "ci") -> proc.Captured:
    """The worktree's ddflow as the ``gate`` gate's command starts it."""
    primary, tree, _mine = lane
    keep = {k: v for k, v in ENV.snapshot().items() if not k.startswith("DDFLOW_")}
    own = {"PYTHONPATH": str(tree), "DDFLOW_RUNNING_GATE": gate, "DDFLOW_AGENT": S.LANE}
    argv = [sys.executable, "-P", "-m", "ddflow", "--repo", str(primary), "ci", "run", *args]
    return proc.capture(argv, timeout=180, cwd=tree, env={**keep, **own}).unwrap()


@pytest.mark.parametrize(
    ("suite", "code", "said"),
    [
        ("echo the suite", 0, "ci: passed"),
        ("echo 'FAILED tests/test_a.py::test_x - boom'; exit 1", 1, "test_x"),
    ],
)
def test_a_nested_full_run_says_its_verdict_and_writes_nothing_in_the_project(
    lane, suite, code, said
):
    _events(lane[0])
    config = lane[0] / ".ddflow" / "config.toml"
    config.write_text(f"[ci]\ncommand = {json.dumps(suite)}\n", encoding="utf-8")
    # as every project that ran a gate has it: the branch's ddflow could not make it
    (lane[2].parent / ".gitignore").write_text("*\n", encoding="utf-8")
    before = S._files(lane[0])
    done = _nested(lane, "--full", "--ref", "main", "--base", "main")
    assert done.returncode == code and said in done.stdout, (done.stdout, done.stderr)
    assert "may not write to the real project" not in done.stderr, done.stderr
    assert parse_run(done.stdout).get("full_pass", False) is (code == 0), (
        "only a pass says it is one"
    )
    assert S._files(lane[0]) == before, "the guard is as it was: nothing of the project changed"


def _gate(repo, monkeypatch, *, code: int = 0, **run) -> tuple[str, list[dict]]:
    """The ci gate of an item whose command prints the record of a nested run (none without ``run``):
    (the gate's outcome, the whole-suite passes on record)."""
    _item_with_ci(repo, monkeypatch, agent="me")
    tree = repo / ".ddflow" / "worktrees" / "T1"
    if run.get("tested_sha"):
        run["tested_sha"] = git(tree, "rev-parse", "HEAD").strip()
    said = f"echo '{run_line(run, run.get('full_pass', False))}'; " if run else ""
    command = f"{said}exit {code} # ddflow ci run --full"
    text = f'[gate.ci]\ncommand = {json.dumps(command)}\n[gates]\ntask_pipeline = ["ci", "merge"]\n'
    (repo / ".ddflow" / "config.toml").write_text(text, encoding="utf-8")
    run_cli_here(repo, "gate", "run", "T1", "ci", agent="me")
    st = state(repo)
    return st.items["T1"].gates["ci"].outcome, st.cadences.get("integration_tests", [])


PASSED = {"scope": "full", "tested_sha": "HEAD", "full_pass": True}


@pytest.mark.parametrize("scope", ["full", "command"])
def test_the_gate_records_the_whole_suite_pass_its_command_may_not(repo, monkeypatch, scope):
    """`command`: what `ci run --full --command ...` says of itself; it counted before, too."""
    outcome, ran = _gate(repo, monkeypatch, **{**PASSED, "scope": scope})
    assert outcome == "passed" and len(ran) == 1 and ran[0]["evidence"]["sha"], ran
    assert "baseline" in ran[0]["evidence"], "counted as `ddflow ci run --full` counts it"


@pytest.mark.parametrize(
    ("code", "run"),
    [
        (0, {}),  # the command says the words and ran nothing
        (0, {"scope": "full", "tested_sha": "HEAD"}),  # a suite that failed under `|| true`
        (0, {"scope": "full", "full_pass": True}),  # on no commit
        (1, PASSED),  # the gate failed for another reason
    ],
)
def test_nothing_else_is_recorded_as_a_whole_suite_pass(repo, monkeypatch, code, run):
    assert _gate(repo, monkeypatch, code=code, **run)[1] == []


def test_the_word_is_the_callers_and_never_an_old_one():
    assert parse_run(run_line({"scope": "full", "full_pass": True})) == {"scope": "full"}
    assert parse_run(run_line({"scope": "full"}, True)) == {"scope": "full", "full_pass": True}


@pytest.mark.parametrize("taken", ["cached", "shared"])
def test_a_result_taken_from_another_run_is_no_new_pass(repo, taken):
    """It would close a phase on tests that ran before the last merge."""
    log = EventLog(repo, "me")
    ev = {"ci_run": {"tested_sha": "a" * 40, "full_pass": True}}
    LEFT._record_full_pass(log, "ci", "T1", "passed", {**ev, taken: True})
    assert [e for e in log.read_all() if e.kind == "cadence.ran"] == []
    LEFT._record_full_pass(log, "ci", "T1", "passed", ev)
    assert len([e for e in log.read_all() if e.kind == "cadence.ran"]) == 1
