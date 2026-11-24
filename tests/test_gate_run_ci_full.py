"""`gate run <id> ci --full`: the whole suite through the gate route that records the outcome
(B8a7795d6f9). `ddflow ci run` had `--full`; `gate run` had none, so a whole-suite ci could only
be started by a route that overwrote the item's ci gate its own way."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api.gates import _with_full
from ddflow.core import outcome as O
from ddflow.services.gates import GateDef


def test_the_ci_gate_command_gains_full_after_the_verb():
    gate = GateDef(id="ci", title="ci", command="ddflow ci run --timeout 60", timeout_s=3600)
    out = _with_full(gate, "T1", "ci")
    assert out.command == "ddflow ci run --full --timeout 60"


def test_full_is_not_added_twice():
    gate = GateDef(id="ci", title="ci", command="ddflow ci run --full", timeout_s=3600)
    assert _with_full(gate, "T1", "ci").command == "ddflow ci run --full"


def test_a_gate_that_is_not_a_ci_run_refuses_full():
    gate = GateDef(id="unit_tests", title="ut", command="pytest -q", timeout_s=60)
    out = _with_full(gate, "T1", "unit_tests")
    assert isinstance(out, O.Outcome) and out.exit == O.REFUSED
    assert "--full" in out.reason


def test_the_cli_takes_full_on_gate_run(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests", "--full")
    assert code == 3 and "--full" in out + err, (code, out, err)
