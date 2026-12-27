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
            ["/bin/sh", "-c", J._wrapped_planned(command, plan), J.WRAPPER],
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


def _nested(tmp_path, seconds: float, first: str = "true;") -> str:
    """A command that starts a job without a scope, which ends by itself after ``seconds``."""
    inner = f"{first} sleep {seconds}; echo done > {shlex.quote(str(tmp_path / 'inner.done'))}"
    code = (
        f"from pathlib import Path; from ddflow.services import jobs as J; "
        f"J.launch({inner!r}, Path({str(tmp_path)!r}), Path({str(tmp_path / 'inner.log')!r}))"
    )
    return f"PYTHONPATH={shlex.quote(CODE)} {shlex.join([sys.executable, '-P', '-c', code])}"


@real
@pytest.mark.parametrize("park", [True, False])
def test_a_nested_job_without_a_scope_outlives_the_job_that_started_it(tmp_path, park):
    _outlives(tmp_path, *_scope_job(tmp_path, _nested(tmp_path, 3), park))


@real
@pytest.mark.parametrize("outer_too", [True, False])
def test_so_does_one_started_where_there_is_no_setsid(tmp_path, outer_too):
    """The launcher uses `nohup` there, so the nested job leads no session."""
    path = _path_with(tmp_path, "sleep", "systemctl", "sh", "nohup", "grep")
    nested = f"PATH={path} {_nested(tmp_path, 3)}"
    _outlives(tmp_path, *_scope_job(tmp_path, nested, True, env_path=path if outer_too else ""))


@real
def test_a_nested_job_that_is_only_being_launched_is_live_work_too(tmp_path):
    """Forked by the launcher, not exec'd yet (roborev 8391): held there by a log nobody reads."""
    log = tmp_path / "inner.log"
    os.mkfifo(log)
    argv = ["/bin/sh", "-c", J._LAUNCH, "echo ran", str(log)]
    name, _log = _scope_job(tmp_path, f"{shlex.join(argv)}\nsleep 1", True)
    held = _loaded(name)
    fd = os.open(log, os.O_RDONLY | os.O_NONBLOCK)  # lets the launch go on, if it is still there
    try:
        assert held
        wait_until(lambda: not _loaded(name), scaled(30))
        assert os.read(fd, 100) == b"ran\n"
    finally:
        os.close(fd)


@real
def test_so_is_one_whose_prefix_has_not_reached_it_yet(tmp_path):
    """`systemd-run` in front of a nested job, before it has made that job's own scope."""
    slow = ["sh", "-c", 'sleep 3; exec "$@"', "slow"]
    done = tmp_path / "inner.done"
    argv = ["/bin/sh", "-c", J._LAUNCH, f"echo done > {done}", str(tmp_path / "inner.log"), *slow]
    name, _log = _scope_job(tmp_path, f"{shlex.join(argv)}\nsleep 1", True)
    assert _loaded(name)
    wait_until(lambda: not _loaded(name), scaled(30))
    assert done.exists()


def _outlives(tmp_path, name: str, _log: Path) -> None:
    assert _loaded(name), "the scope holds the nested job"
    wait_until(lambda: J.logged_exit(str(tmp_path / "inner.log")) is not None, scaled(30))
    assert J.logged_exit(str(tmp_path / "inner.log")) == 0
    assert (tmp_path / "inner.done").exists()
    wait_until(lambda: not _loaded(name), scaled(30))  # it goes with the last process in it


def _path_with(tmp_path, *tools: str) -> str:
    """A PATH that holds ``tools`` and nothing else."""
    held = tmp_path / "bin"
    held.mkdir()
    for tool in tools:
        (held / tool).symlink_to(shutil.which(tool))
    return str(held)


@real
def test_what_a_finished_nested_job_left_behind_does_not_hold_the_scope(tmp_path):
    """Its loop is a fork of the nested wrapper and has that one's command line."""
    loop = _nested(tmp_path, 0, first="(while :; do sleep 1; done) &")
    done = shlex.quote(str(tmp_path / "inner.done"))
    name, _log = _scope_job(
        tmp_path, f"{loop}\nwhile [ ! -e {done} ]; do sleep 0.2; done; sleep 1", True
    )
    wait_until(lambda: not _loaded(name), scaled(30))


@real
@pytest.mark.parametrize("quotes", ["{0}.scope", "held {0}.scope 2>/dev/null || systemctl"])
def test_a_nested_job_that_names_the_outer_scope_is_still_a_nested_job(
    tmp_path, monkeypatch, quotes
):
    monkeypatch.setattr(U, "_token", lambda: "f00d" + os.urandom(3).hex())
    name = U.unit_name("test", "teardown")
    monkeypatch.setattr(U, "unit_name", lambda *_a: name)
    look = f"echo {shlex.quote(quotes.format(name))}"
    assert _scope_job(tmp_path, _nested(tmp_path, 3, first=f"{look};"), True)[0] == name
    assert _loaded(name)
    wait_until(lambda: J.logged_exit(str(tmp_path / "inner.log")) == 0, scaled(30))


@real
def test_a_scope_nobody_could_look_into_is_left_alone(tmp_path):
    """No grep on PATH: whether a nested job is there is unknown, so nothing is stopped."""
    path = _path_with(tmp_path, "sleep", "systemctl", "setsid", "sh")
    name, _log = _scope_job(tmp_path, "setsid sleep 4 &", True, env_path=path)
    assert _loaded(name)
    wait_until(lambda: not _loaded(name), scaled(30))


@real
def test_a_process_that_could_not_be_examined_keeps_the_scope(tmp_path):
    """A grep that works on a pipe and fails on that process's arguments (roborev 8385)."""
    path = _path_with(tmp_path, "sleep", "systemctl", "setsid", "sh")
    grep = tmp_path / "bin" / "grep"
    grep.write_text(
        f'#!/bin/sh\ncase "$*" in */proc/*) exit 2;; esac\nexec {shutil.which("grep")} "$@"\n'
    )
    grep.chmod(0o755)
    name, _log = _scope_job(tmp_path, "setsid sleep 4 &", True, env_path=path)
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
    "left",
    [
        f"sh -c 'echo {J.EXIT_MARK}; sleep 300; :' &",
        f"setsid sh -c ': {J.WRAPPER} x; sleep 300; :' &",
        f"setsid sh -c 'sleep 300; :' sh {J.WRAPPER} &",
        f"setsid /bin/sh -c 'sleep 300; :' sh {J.WRAPPER} &",
        "setsid sleep 300 &",
        "(while :; do sleep 1; done) &",
        "setsid sh -c 'sleep 300; :' &",
    ],
)
def test_what_a_command_leaves_behind_still_goes_with_its_scope(tmp_path, left):
    name, _log = _scope_job(tmp_path, f"{left}\ntrue", True)
    try:  # stopped, not ended by itself: 200 s in all (`wait_until` scales), of the sleep's 300
        wait_until(lambda: not _loaded(name), 200 / scaled(1))
    finally:
        subprocess.run(["systemctl", "--user", "stop", f"{name}.scope"], check=False)
