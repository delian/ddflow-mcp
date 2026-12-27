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
from pathlib import Path

import pytest
from _wait import wait_until

from ddflow.adapters import proc_server as PS
from ddflow.adapters import proc_watch as PW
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


# -- the owner's own scope is stopped, and the watcher with it (B786036da6a): real scopes ---------


def _active(unit: str) -> bool:
    got = subprocess.run(
        ["systemctl", "--user", "is-active", f"{unit}.scope"], capture_output=True, text=True
    )
    assert got.stdout.strip() in ("active", "inactive", "deactivating", "failed"), got.stderr
    return got.stdout.strip() == "active"


@pytest.mark.skipif(not SS.systemd_available(), reason="no systemd user manager here")
@pytest.mark.parametrize("kind", ["job", "lane", "ci"])
@pytest.mark.parametrize("end", ["stop", "owner killed, then stop", "kill"])
def test_a_suite_scope_ends_with_the_scope_its_owner_runs_in(tmp_path, end, kind):
    token = f"{os.getpid()}-{os.urandom(3).hex()}"
    outer, inner = f"ddflow-{kind}-test-outer-{token}", f"ddflow-ci-test-inner-{token}"
    up = tmp_path / "up"
    owner = (
        "from ddflow.infra import proc as P; "
        f"P.run_shell('setsid sleep 300 & echo > {up}; sleep 300', scope={inner!r}, timeout_s=300)"
    )
    code = str(Path(__file__).resolve().parents[1])
    run = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={outer}", "--"]
    p = subprocess.Popen(
        [*run, sys.executable, "-P", "-c", owner], env={**os.environ, "PYTHONPATH": code}
    )
    ctl = ["systemctl", "--user"]
    try:
        wait_until(up.exists, 30, what="the suite's start")
        assert _active(inner) and _active(outer)
        if end.startswith("owner"):  # `systemd-run --scope` became the command: p IS the owner
            assert b"run_shell" in Path(f"/proc/{p.pid}/cmdline").read_bytes()
            p.kill()
        subprocess.run(
            [*ctl, *(["kill", "-s", "KILL"] if end == "kill" else ["stop"]), f"{outer}.scope"]
        )
        wait_until(lambda: not _active(inner), 15, what="the end of the suite scope")
    finally:
        subprocess.run([*ctl, "stop", f"{outer}.scope", f"{inner}.scope"], capture_output=True)
        p.wait(timeout=30)


@pytest.mark.skipif(not SS.systemd_available(), reason="no systemd user manager here")
def test_a_suite_does_not_start_once_the_scope_of_its_owner_is_gone(tmp_path, monkeypatch):
    """`BindsTo` requires that scope as well, so systemd refuses the start: no ownerless suite."""
    token = f"{os.getpid()}-{os.urandom(3).hex()}"
    listed = tmp_path / "cgroup"
    monkeypatch.setattr(PW, "_CGROUP", listed)
    for own, starts in (("", True), (f"ddflow-job-test-gone-{token}.scope", False)):
        listed.write_text(f"0::/u/{own}\n")
        ran = tmp_path / f"ran-{starts}"
        line = PS._spawn(f"echo > {ran}", f"ddflow-ci-test-late-{token}-{starts}", 60)
        got = subprocess.run(line, shell=True, capture_output=True, text=True, timeout=60)
        assert ((got.returncode == 0), ran.exists()) == (starts, starts), got.stderr


@pytest.mark.parametrize(
    ("text", "bound"),
    [
        ("0::/user.slice/user@1.service/app.slice/ddflow-job-a-1.scope\n", "ddflow-job-a-1"),
        ("1:name=systemd:/u/ddflow-lane-b.scope\n0::/\n", "ddflow-lane-b"),
        ("0::/u/ddflow-ci-c.scope/below\n", ""),
        ("0::/u/session-3.scope\n", ""),
        ("0::/u/ddflow-other-c.scope\n", ""),
        ("0::/u/ddflow-job-a b.scope\n", ""),
        (None, ""),
    ],
)
def test_only_a_scope_ddflow_made_is_bound_to(tmp_path, monkeypatch, text, bound):
    listed = tmp_path / "cgroup"
    if text is not None:
        listed.write_text(text)
    monkeypatch.setattr(PW, "_CGROUP", listed)
    line = PS._spawn("true", "ddflow-ci-x", 60)
    assert ("--property=BindsTo=" + bound + ".scope" in line.split()) == bool(bound)
    assert bound or "BindsTo" not in line
