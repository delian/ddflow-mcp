"""B-scenarios-fail-inside-ci-gate: a scenario's project is its own, whatever runs the suite.

The ci gate tells its command DDFLOW_RUNNING_GATE=ci, and a `ddflow ci run` inside it leaves the
record to that gate. A scenario inherited the word, so the full run of its scratch project recorded
nothing and its phase would not close: every whole-suite ci run through the gate was red."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "demos"))
import harness

from ddflow.api import cirun
from ddflow.infra.log import EventLog

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    """A scenario's scratch project, set up as the ci gate's command starts it."""
    for marker in ("CLAUDECODE", "DDFLOW_AGENT"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv(cirun.IN_GATE_ENV, "ci")
    sc = harness.Scenario("gated", tmp_path / "work")
    sc.make_repo("proj", {"a.txt": "a"})
    sc.ddflow("init")
    return sc


def _full_passes(sc) -> int:
    events = EventLog(sc.repo, "reader").read_all()
    return sum(e.kind == "cadence.ran" and e.subject == "integration_tests" for e in events)


def test_a_scenarios_full_run_is_recorded_in_its_own_project(scenario):
    scenario.ddflow("ci", "run", "--full", "--command", "sh -c true")
    assert _full_passes(scenario) == 1


def test_so_is_one_asked_over_its_mcp_server(scenario):
    client = harness.McpClient(scenario.repo, ROOT, agent="alpha")
    try:
        said, code = client.tool("ddflow_ci", action="run", full=True, command="sh -c true")
    finally:
        client.close()
    assert code == 0, said
    assert _full_passes(scenario) == 1


def test_the_operators_settings_are_made_outside_the_gate_too(scenario, monkeypatch):
    seen = []
    real = harness.subprocess.run
    monkeypatch.setattr(
        harness.subprocess,
        "run",
        lambda *a, **kw: seen.append(cirun.IN_GATE_ENV in kw["env"]) or real(*a, **kw),
    )
    scenario.operator_config("ci.on_merge", "off")
    assert seen == [False]
