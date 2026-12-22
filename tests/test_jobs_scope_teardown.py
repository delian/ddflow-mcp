"""PC-shared-daemon-unit: a job's own scope is stopped once its command has ended.

A detached job runs in a transient scope of its own. A child it left behind (a companion daemon
the command started, a `setsid` helper) kept that scope loaded for days. The wrapper now ends the
scope after the exit line is written, naming only the unit the plan itself made. The scripts run
here for real, with a stub `systemctl` first on PATH: no real unit is ever stopped.
"""

from __future__ import annotations

import os
import stat
import subprocess

import pytest

from ddflow.services import jobs as J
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
