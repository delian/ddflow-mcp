"""Bdf64d92e87: every stage of one ci run (hooks, selected tests, always tests) gets a scope unit
name of its own, and a name still loaded is skipped.

The regression: `runner_stages` passed ONE unit name to every `CommandRunner.run` of a run; when
the previous stage's scope was still loaded (a failed scope is kept unless collected), the next
stage failed with `Unit ddflow-ci-... was already loaded or has a fragment file` and the whole ci
run exited 1 on an infrastructure message. Every test uses the FAKE `systemd-run` / `systemctl`
of tests/fake_systemd_support.py: no real unit is started, stopped or inspected.
"""

from __future__ import annotations

import re

import pytest
from test_ci_always_tests import PASSING
from test_ci_selected_scope import _branch, _calls, _write, project, stubs  # noqa: F401

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services.ci import suite_scope as S
from tests import fake_systemd_support as FS

SAFE = re.compile(r"^[A-Za-z0-9_.-]+$")


@pytest.fixture
def fake_systemd(tmp_path, monkeypatch):
    return FS.install(tmp_path, monkeypatch)


def _cfg(mode: str = "auto") -> Config:
    cfg = Config()
    cfg.ci.suite_scope = mode
    return cfg


def _units(log) -> list[str]:
    """The `--unit=` of every scope the fake was asked to start, probe excluded, in order."""
    found = re.findall(r"--unit=(\S+)", log.read_text(encoding="utf-8"))
    return [u for u in found if not u.startswith("ddflow-probe-")]


def test_each_stage_of_a_plan_gets_its_own_valid_unit(fake_systemd):
    plan = S.plan(_cfg(), owner="HEAD of /tmp/x (pid 1)")
    names = [plan.next_unit() for _ in range(4)]
    assert len(set(names)) == 4, names
    assert names[0] == plan.unit, "the first stage keeps the name the plan reported"
    assert all(n.startswith("ddflow-ci-") and SAFE.match(n) for n in names), names
    assert plan.evidence()["scopes"] == ",".join(names)


def test_a_name_still_loaded_is_skipped_and_the_stage_still_starts(fake_systemd, monkeypatch):
    _log, taken = fake_systemd
    pid = S._proc.current_pid()
    tokens = iter(["t1", "t2", "t3", "t4"])
    monkeypatch.setattr(S, "token", lambda: next(tokens))
    monkeypatch.setattr(S, "systemd_available", lambda: True)  # the probe would use a token
    plan = S.plan(_cfg(), owner="o")
    assert plan.unit == f"ddflow-ci-o-{pid}-t1"
    taken.write_text(
        f"ddflow-ci-o-{pid}-t2\n", encoding="utf-8"
    )  # the previous scope, still loaded
    assert plan.next_unit() == plan.unit  # first stage
    assert plan.next_unit() == f"ddflow-ci-o-{pid}-t3", "a loaded name must be skipped"


def test_every_name_loaded_runs_the_stage_in_the_watcher_in_auto(fake_systemd, monkeypatch):
    _log, taken = fake_systemd
    pid = S._proc.current_pid()
    monkeypatch.setattr(S, "token", lambda: "same")
    monkeypatch.setattr(S, "systemd_available", lambda: True)
    plan = S.plan(_cfg(), owner="o")
    assert plan.unit, "the plan's own name was free"
    taken.write_text(f"ddflow-ci-o-{pid}-same\n", encoding="utf-8")
    assert plan.next_unit() == plan.unit
    assert plan.next_unit() == "", "no free name after the tries: this stage runs in the watcher"


def test_the_off_and_refused_plans_name_no_unit(monkeypatch):
    monkeypatch.setattr(S, "systemd_available", lambda: False)
    assert S.plan(_cfg("off"), owner="o").next_unit() == ""
    assert S.plan(_cfg("auto"), owner="o").next_unit() == ""
    assert S.plan(_cfg("required"), owner="o").next_unit() == ""
    assert S.ScopePlan("off").next_unit() == ""


def test_the_scope_wrapper_collects_the_unit(fake_systemd):
    from ddflow.adapters.proc_server import _spawn

    assert "--collect" in _spawn("true", "ddflow-ci-x", 60).split()


def test_a_full_ci_run_gives_every_stage_its_own_scope(project, stubs, fake_systemd, monkeypatch):  # noqa: F811
    """THE regression end to end: hooks, selected tests and always tests, each a stage, against a
    systemd that keeps every unit it ever started loaded (a failed scope not collected): reusing
    one name failed the second stage, so the run exited 1."""
    log, _taken = fake_systemd
    monkeypatch.setenv("FAKE_SD_KEEP", "1")
    _write(project, {"tests/test_constants_ratchet.py": PASSING})
    _branch(project, {"pkg/mod.py": "A = 2\nNEW_LIMIT = 5\n"})
    cfg = Config.load(project)
    cfg.ci.suite_scope = "auto"
    res = CI.run(project, cfg, base="main", for_item=True)
    assert res.ok, res.reason
    assert len(_calls(stubs, "pytest")) == 2, "the selected and the always stage both ran"
    units = _units(log)
    assert len(units) == 3 and len(set(units)) == 3, units
    assert all(SAFE.match(u) for u in units), units
    assert log.read_text(encoding="utf-8").count("--collect") >= 3
