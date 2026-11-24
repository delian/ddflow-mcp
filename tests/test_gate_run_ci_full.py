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


def test_gate_run_ci_with_full_executes_the_whole_suite_command(repo, monkeypatch):
    """The wiring: `full=True` reaches the command `_execute` runs, `--timeout` kept."""
    import ddflow.api.gates._run as RUNMOD
    from ddflow.api import gates as AG

    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text("[worktree]\nenabled = false\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree")
    seen: list[str] = []

    def fake_execute(log, cfg, repo_, agent, it, item, gate, **run):
        seen.append(run["gdef"].command)
        return "passed", {"note": "fake"}, ""

    monkeypatch.setattr(RUNMOD, "_execute", fake_execute)
    out = AG.run(repo, "T1", "ci", agent="agent-a", timeout_s=120, full=True)
    assert out.exit == O.OK, out
    assert seen == ["ddflow ci run --full --timeout 120"], seen
    seen.clear()
    AG.run(repo, "T1", "ci", agent="agent-a")
    assert seen and "--full" not in seen[0], seen
