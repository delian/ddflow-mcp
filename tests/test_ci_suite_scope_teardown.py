"""PC-scope-teardown: a suite scope is stopped when its stage ends, on every path.

Only a unit name the plan itself handed to a stage is ever stopped, through the `ScopeControl`
port (a fake here): nothing real is stopped, and nothing a ledger of ddflow's own starts does
not name.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time

import pytest

from ddflow.adapters import proc_server as PS
from ddflow.adapters.fakes.scopecontrol import FakeScopeControl
from ddflow.services.ci import runner_stages as RS
from ddflow.services.ci import suite_scope as SS


def _plan(mode="auto"):
    return SS.ScopePlan(mode, "ddflow-ci-own-1-aaa111", owner="own", pid=1)


def test_a_released_unit_is_stopped_once_and_remembered():
    plan, ctl = _plan(), FakeScopeControl()
    name = plan.next_unit()
    assert plan.release(name, ctl) is True
    assert plan.release(name, ctl) is False, "a second release of the same stage does nothing"
    assert ctl.stopped == [name] and plan.stopped == [name]
    assert plan.evidence()["stopped"] == name


def test_a_name_the_plan_never_handed_out_is_never_stopped():
    plan, ctl = _plan(), FakeScopeControl()
    plan.next_unit()
    assert plan.release("ddflow-ci-someone-else-9-bbb222", ctl) is False
    assert plan.release("", ctl) is False
    assert ctl.stopped == []


def test_the_watcher_plan_has_nothing_to_stop():
    plan, ctl = SS.ScopePlan("off", ""), FakeScopeControl()
    assert plan.next_unit() == ""
    assert plan.release("", ctl) is False and ctl.stopped == []


def test_the_contained_stage_stops_its_unit_when_the_stage_raises():
    plan, ctl = _plan(), FakeScopeControl()
    with pytest.raises(RuntimeError), RS.contained(plan, ctl) as unit:
        assert unit == "ddflow-ci-own-1-aaa111"
        raise RuntimeError("stage blew up")
    assert ctl.stopped == ["ddflow-ci-own-1-aaa111"]


def test_the_contained_stage_stops_its_unit_on_a_normal_end_and_for_each_stage():
    plan, ctl = _plan(), FakeScopeControl()
    seen = []
    for _ in range(2):
        with RS.contained(plan, ctl) as unit:
            seen.append(unit)
    assert len(set(seen)) == 2 or ctl.stopped == seen  # a fresh name per stage, each stopped
    assert ctl.stopped == [u for u in seen if u]


def test_without_a_plan_the_stage_runs_in_the_watcher_and_stops_nothing():
    ctl = FakeScopeControl()
    with RS.contained(None, ctl) as unit:
        assert unit == ""
    assert ctl.stopped == []


# -- the owner watcher: stops the unit when its group is gone or the owner dies ----------------


def _fake_systemctl(tmp_path):
    log = tmp_path / "calls.txt"
    exe = tmp_path / "systemctl"
    exe.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return log


def _run_watcher(tmp_path, unit, group_line):
    """Run the real watcher script as the owner would, with a stub systemctl first on PATH."""
    log = _fake_systemctl(tmp_path)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    p = subprocess.Popen(
        [sys.executable, "-c", PS._WATCHER, str(os.getpid()), "ddflow-owner-watch", unit],
        stdin=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    p.communicate(group_line, timeout=20)
    return log, p.returncode


def test_the_watcher_stops_the_unit_once_the_guarded_group_is_gone(tmp_path):
    # a group id no process leads: the group is "gone" at once, as when the suite's shell ended
    log, code = _run_watcher(tmp_path, "ddflow-ci-own-1-aaa111", "4194000\n")
    assert code == 0
    end = time.monotonic() + 5
    while not log.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert log.read_text().split() == ["--user", "stop", "ddflow-ci-own-1-aaa111.scope"]


def test_the_watcher_refuses_a_foreign_unit_name(tmp_path):
    log, code = _run_watcher(tmp_path, "sshd", "4194000\n")
    assert code == 0 and not log.exists()


def test_the_watcher_with_no_unit_behaves_as_before(tmp_path):
    log, code = _run_watcher(tmp_path, "", "4194000\n")
    assert code == 0 and not log.exists()
