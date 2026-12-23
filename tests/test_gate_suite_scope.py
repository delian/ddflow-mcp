"""Bgate-suite-no-scope: the unit_tests gate and the baseline probe runs go in a scope too.

Only `ddflow ci run` contained its suite; a command gate that runs the suite (the unit_tests gate,
and the probes of the base-red measurement, which are gate runs) left whatever escaped its process
group to live on. They now take the plan `[ci].suite_scope` already defines, and the scope is
stopped when the run ends. Everything here is fake: the plan, the control, and the runner (the
command itself runs without a scope; no systemd unit is made or stopped).
"""

from __future__ import annotations

import pytest

from ddflow.adapters import scopecontrol as SC
from ddflow.adapters.fakes.scopecontrol import FakeScopeControl
from ddflow.config import Config
from ddflow.services import cmdrunner
from ddflow.services.ci import suite_scope as SS
from ddflow.services.gates import runner as R
from ddflow.services.gates.defs import GateDef

UNIT = "ddflow-ci-unit_tests-1-abc123"


def _cfg() -> Config:
    cfg = Config()
    cfg.suites.max_concurrent = 1
    cfg.suites.load_ceiling_per_core = 1e9
    cfg.ci.suite_wait_s = 0
    return cfg


def _gate(command: str = "python -c pass tests/test_a.py", gid: str = "unit_tests") -> GateDef:
    return GateDef(id=gid, title=gid, command=command)


@pytest.fixture
def seen(monkeypatch, tmp_path):
    """Records the unit name each run was given and the stops asked; the run itself is plain."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    units: list[str] = []
    real = cmdrunner.CommandRunner.run

    def spy(self, *a, **k):
        units.append(k.pop("suite_scope", ""))
        return real(self, *a, **k)

    monkeypatch.setattr(cmdrunner.CommandRunner, "run", spy)
    control = FakeScopeControl()
    monkeypatch.setattr(SC, "DEFAULT", control)
    monkeypatch.setattr(
        SS, "plan", lambda cfg, owner="ci": SS.ScopePlan("auto", UNIT, owner=owner, pid=1)
    )
    return units, control


def test_the_unit_tests_gate_runs_in_a_scope_and_the_scope_is_stopped(seen, tmp_path):
    units, control = seen
    outcome, _ = R.run_command_gate(_gate(), tmp_path, cfg=_cfg())
    assert outcome == "passed"
    assert units == [UNIT]
    assert control.stopped == [UNIT]


def test_a_baseline_probe_run_is_a_gate_run_and_is_contained_too(seen, tmp_path):
    units, control = seen
    R.run_command_gate(_gate("python -c pass tests/test_a.py", "ci"), tmp_path, cfg=_cfg())
    assert units == [UNIT] and control.stopped == [UNIT]


def test_a_failing_gate_still_stops_its_scope(seen, tmp_path):
    _units, control = seen
    outcome, _ = R.run_command_gate(
        _gate('python -c "import sys; sys.exit(3)" tests/test_a.py'), tmp_path, cfg=_cfg()
    )
    assert outcome == "failed" and control.stopped == [UNIT]


def test_a_gate_that_is_not_a_suite_runner_is_not_scoped(seen, tmp_path):
    units, control = seen
    R.run_command_gate(_gate("true", "lint"), tmp_path, cfg=_cfg())
    assert units == [""] and control.stopped == []


def test_a_host_without_systemd_runs_in_the_watcher_as_before(seen, tmp_path, monkeypatch):
    units, control = seen
    monkeypatch.setattr(SS, "plan", lambda cfg, owner="ci": SS.ScopePlan("off", ""))
    outcome, _ = R.run_command_gate(_gate(), tmp_path, cfg=_cfg())
    assert outcome == "passed" and units == [""] and control.stopped == []


def test_required_without_systemd_makes_the_gate_unavailable_never_uncontained(
    seen, tmp_path, monkeypatch
):
    units, _control = seen
    monkeypatch.setattr(
        SS, "plan", lambda cfg, owner="ci": SS.ScopePlan("required", "", "needs systemd-run")
    )
    outcome, ev = R.run_command_gate(_gate("touch ran tests/test_a.py"), tmp_path, cfg=_cfg())
    assert outcome == "unavailable" and "needs systemd-run" in ev["reason"]
    assert ev["waited_s"] == 0.0  # the refusal reads like a busy suite, no wait happened
    assert not (tmp_path / "ran").exists() and units == []
