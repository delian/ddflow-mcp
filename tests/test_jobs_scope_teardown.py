"""PC-shared-daemon-unit: a job's own scope is stopped once its command has ended.

A detached job runs in a transient scope of its own. A child it left behind (a companion daemon
the command started, a `setsid` helper) kept that scope loaded for days. The wrapper now ends the
scope after the exit line is written, naming only the unit the plan itself made. The scripts run
here for real, with a stub `systemctl` first on PATH: no real unit is ever stopped.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from _wait import scaled, wait_until

from ddflow.services import jobs as J
from ddflow.services.ci.suite_scope import systemd_available
from ddflow.services.lanes import unit as U
from ddflow.services.lanes.unit import UnitPlan

UNIT = "ddflow-job-lane-1-abc123"


def _run(tmp_path, plan: UnitPlan, command: str):
    log = tmp_path / "calls.txt"
    exe = tmp_path / "systemctl"
    seen = tmp_path / "log-when-stopped.txt"
    out = tmp_path / "job.log"
    exe.write_text(f'#!/bin/sh\necho "$@" >> {log}\ncat {out} > {seen}\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    with out.open("w") as sink:
        done = subprocess.run(
            ["/bin/sh", "-c", J._wrapped_planned(command, plan)],
            stdout=sink,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    done.stdout = out.read_text()
    return done, log


@pytest.mark.parametrize("park", [True, False])
def test_the_scope_is_stopped_after_the_exit_line_and_the_code_survives(tmp_path, park):
    done, log = _run(tmp_path, UnitPlan("auto", unit=UNIT, park=park), "echo hi; exit 7")
    assert done.returncode == 7
    out = tmp_path / "job.log"
    out.write_text(done.stdout)
    assert J.logged_exit(str(out)) == 7, "the exit line is written before the scope goes"
    assert log.read_text().split() == ["--user", "stop", "--no-block", f"{UNIT}.scope"]
    when = (tmp_path / "log-when-stopped.txt").read_text()
    assert J.EXIT_MARK in when, "the exit line was already in the log when the stop was asked"


@pytest.mark.parametrize("park", [True, False])
def test_the_plain_launch_has_no_scope_to_stop(tmp_path, park):
    done, log = _run(tmp_path, UnitPlan("off", park=park), "exit 0")
    assert done.returncode == 0 and not log.exists()


@pytest.mark.parametrize("bad", ["sshd", "ddflow-job-x;rm", "ddflow-ci-x-1-a", "ddflow-job-../x"])
def test_a_unit_name_that_is_not_a_ddflow_job_scope_is_never_stopped(tmp_path, bad):
    done, log = _run(tmp_path, UnitPlan("auto", unit=bad, park=False), "exit 0")
    assert done.returncode == 0 and not log.exists()


def test_a_command_that_fails_still_stops_the_scope(tmp_path):
    done, log = _run(tmp_path, UnitPlan("auto", unit=UNIT, park=True), "exit 3")
    assert done.returncode == 3 and log.exists()


# --- a real scope: what is still alive in it when its job ends (B6825373161) ---

CODE = str(Path(__file__).resolve().parents[1])
real = pytest.mark.skipif(not systemd_available(), reason="no systemd user manager here")


def _scope_job(tmp_path, command: str, park: bool, env_path: str = "") -> tuple[str, Path]:
    """Run ``command`` as a job in a scope of its own; the unit and the log, once its wrapper is gone,
    so after the stop was asked, or was not."""
    name = U.unit_name("test", "teardown")
    argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={name}", "--"]
    if env_path:  # the wrapper itself runs with this PATH
        argv += ["/usr/bin/env", f"PATH={env_path}"]
    log = tmp_path / "outer.log"
    pid = J.launch(command, tmp_path, log, UnitPlan("auto", unit=name, argv=argv, park=park))
    wait_until(lambda: J.logged_exit(str(log)) is not None, scaled(30))
    assert J.logged_exit(str(log)) == 0, log.read_text()
    wait_until(lambda: not J.alive(pid), scaled(30))
    return name, log


def _loaded(name: str) -> bool:
    got = subprocess.run(
        ["systemctl", "--user", "is-active", f"{name}.scope"], capture_output=True, text=True
    )
    state = got.stdout.strip()  # an error of systemctl is no answer, so no "stopped" either
    assert state in ("active", "inactive", "deactivating", "failed"), (state, got.stderr)
    return state == "active"


def _nested(tmp_path, seconds: float, before: str = "", first: str = ":") -> str:
    """A command that starts a job without a scope, which ends by itself after ``seconds``."""
    inner = f"{first}; sleep {seconds}; echo done > {shlex.quote(str(tmp_path / 'inner.done'))}"
    code = (
        f"from pathlib import Path; from ddflow.services import jobs as J; {before}"
        f"J.launch({inner!r}, Path({str(tmp_path)!r}), Path({str(tmp_path / 'inner.log')!r}))"
    )
    return f"PYTHONPATH={shlex.quote(CODE)} {shlex.join([sys.executable, '-P', '-c', code])}"


@real
@pytest.mark.parametrize("park,setsid", [(True, True), (False, True), (True, False)])
def test_a_nested_job_without_a_scope_outlives_the_job_that_started_it(
    tmp_path, monkeypatch, park, setsid
):
    """Also where the launcher has no `setsid` and uses `nohup`: no session of its own then."""
    if not setsid:
        monkeypatch.setattr(J, "_LAUNCH", J._LAUNCH.replace("command -v setsid", "false"))
    launcher = "" if setsid else "J._LAUNCH = J._LAUNCH.replace('command -v setsid', 'false'); "
    name, _log = _scope_job(tmp_path, _nested(tmp_path, 3, launcher), park)
    assert _loaded(name), "the scope holds the nested job"
    wait_until(lambda: J.logged_exit(str(tmp_path / "inner.log")) is not None, scaled(30))
    assert J.logged_exit(str(tmp_path / "inner.log")) == 0
    assert (tmp_path / "inner.done").exists()
    wait_until(lambda: not _loaded(name), scaled(30))  # it goes with the last process in it


@real
@pytest.mark.parametrize("quotes", ["{0}.scope", "held {0}.scope 2>/dev/null || systemctl"])
def test_a_nested_job_that_names_the_outer_scope_is_still_a_nested_job(
    tmp_path, monkeypatch, quotes
):
    monkeypatch.setattr(U, "_token", lambda: "f00d" + os.urandom(3).hex())
    name = U.unit_name("test", "teardown")
    monkeypatch.setattr(U, "unit_name", lambda *_a: name)
    look = f"echo {shlex.quote(quotes.format(name))}"
    assert _scope_job(tmp_path, _nested(tmp_path, 3, first=look), True)[0] == name
    assert _loaded(name)
    wait_until(lambda: J.logged_exit(str(tmp_path / "inner.log")) == 0, scaled(30))


@real
def test_a_scope_nobody_could_look_into_is_left_alone(tmp_path):
    """No grep and no cmp on PATH: whether a nested job is there is unknown, so nothing is stopped."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("sleep", "systemctl", "setsid", "sh"):
        (tools / tool).symlink_to(shutil.which(tool))
    name, _log = _scope_job(tmp_path, "setsid sleep 4 &", True, env_path=str(tools))
    assert _loaded(name)
    wait_until(lambda: not _loaded(name), scaled(30))


@real
@pytest.mark.skipif(not shutil.which("tmux"), reason="no tmux here")
def test_a_tmux_server_started_in_the_scope_keeps_it(tmp_path):
    sock = f"ddflow-test-{os.getpid()}"
    name, _log = _scope_job(tmp_path, f"tmux -L {sock} new-session -d -s lane 'sleep 60'", True)
    try:
        assert _loaded(name)
        alive = subprocess.run(["tmux", "-L", sock, "has-session", "-t", "lane"], check=False)
        assert alive.returncode == 0
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], check=False)
    wait_until(lambda: not _loaded(name), scaled(30))


@real
@pytest.mark.parametrize(
    "left", ["setsid sleep 300 &", "(while :; do sleep 1; done) &", "setsid sh -c 'sleep 300; :' &"]
)
def test_what_a_command_leaves_behind_still_goes_with_its_scope(tmp_path, left):
    name, _log = _scope_job(tmp_path, f"{left}\ntrue", True)
    wait_until(lambda: not _loaded(name), scaled(30))
