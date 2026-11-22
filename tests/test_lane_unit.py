"""RS-lane-unit: a detached job runs in its own named systemd user scope, with a park record, and
falls back to the plain setsid launch where systemd cannot run one.

Why: a `setsid` job stays in the cgroup of the unit that started it (claude-rc@<project>.service,
KillMode=control-group), so a stop of that unit, and of the user manager, killed every detached
gate run and lane supervisor on 2026-11-21. A transient scope of its own survives a restart of the
hosting unit (not a reboot, not a user-manager stop: the docs say so).

Every test here uses a FAKE `systemd-run` and `systemctl` found first on PATH: the suite never
starts, stops or inspects a real unit of the host.
"""

from __future__ import annotations

import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.model import Job
from ddflow.services import jobs as J
from ddflow.services.lanes import unit as U

# The fake: logs its argv (one line per call) to $FAKE_SD_LOG, refuses a unit named in
# $FAKE_SD_TAKEN with systemd's own message, and otherwise execs the command after `--`, like the
# real `systemd-run --scope` (same pid, command runs in the caller's environment).
_FAKE_RUN = """#!/bin/sh
echo "$*" >> "$FAKE_SD_LOG"
unit=
for a in "$@"; do
  case "$a" in
    --unit=*) unit=${a#--unit=} ;;
    --) shift; break ;;
  esac
  shift
done
if [ -n "$unit" ] && grep -qx "$unit" "$FAKE_SD_TAKEN" 2>/dev/null; then
  echo "Failed to start transient scope unit: Unit $unit.scope was already loaded or has a fragment file." >&2
  exit 1
fi
exec "$@"
"""

_FAKE_CTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_SD_LOG"
last=
for a in "$@"; do last=$a; done
unit=${last%.scope}
if grep -qx "$unit" "$FAKE_SD_TAKEN" 2>/dev/null; then echo loaded; else echo not-found; fi
"""


def _exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def fake_systemd(tmp_path, monkeypatch):
    """A PATH whose `systemd-run` and `systemctl` are the fakes; returns (log file, taken file)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "systemd-run", _FAKE_RUN)
    _exe(bindir / "systemctl", _FAKE_CTL)
    log, taken = tmp_path / "sd.log", tmp_path / "sd.taken"
    log.write_text("", encoding="utf-8")
    taken.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SD_LOG", str(log))
    monkeypatch.setenv("FAKE_SD_TAKEN", str(taken))
    return log, taken


@pytest.fixture
def no_systemd(tmp_path, monkeypatch):
    """A PATH with neither `systemd-run` nor `systemctl` (a container, a bare host)."""
    bindir = tmp_path / "nosd"
    bindir.mkdir()
    for tool in (
        "sh",
        "setsid",
        "nohup",
        "sleep",
        "date",
        "printf",
        "true",
        "cat",
        "env",
        "git",
        "uname",
        "ls",
    ):
        real = next(
            (
                Path(d) / tool
                for d in os.environ["PATH"].split(os.pathsep)
                if (Path(d) / tool).exists()
            ),
            None,
        )
        if real is not None:
            (bindir / tool).symlink_to(real)
    monkeypatch.setenv("PATH", str(bindir))


def _cfg(mode: str = "auto", park: bool = True) -> Config:
    cfg = Config()
    cfg.lanes.job_unit = mode
    cfg.lanes.job_park = park
    return cfg


def _wait(pred, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return bool(pred())


def _job(pid: int, log: Path) -> Job:
    return Job(id="J", pid=pid, host=J.host(), proc_start=J.proc_start(pid), log=str(log))


def test_the_unit_name_is_safe_bounded_prefixed_and_unique():
    a = U.unit_name("rs-l3", "RS-lane-unit")
    b = U.unit_name("rs-l3", "RS-lane-unit")
    assert a.startswith(U.PREFIX) and a != b, "two launches of one item must not share a unit"
    ugly = U.unit_name("a b/c;d", "x" * 400)
    assert len(ugly) <= 120 and set(ugly) <= set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
    )
    assert U.unit_name("", "").startswith(U.PREFIX)


def test_plan_off_is_the_plain_setsid_launch(fake_systemd):
    plan = U.plan(_cfg("off"), owner="w", item="T")
    assert plan.mode == "off" and plan.unit == "" and not plan.refusal
    assert plan.evidence()["unit"] == "setsid"
    assert fake_systemd[0].read_text(encoding="utf-8") == "", "off must not even probe systemd"


def test_plan_auto_takes_a_unit_when_systemd_runs_one(fake_systemd):
    plan = U.plan(_cfg("auto"), owner="w", item="T")
    assert plan.mode == "auto" and plan.unit.startswith(U.PREFIX) and not plan.fallback
    assert plan.argv[:5] == ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    assert f"--unit={plan.unit}" in plan.argv and plan.argv[-1] == "--"
    assert plan.evidence()["unit"] == plan.unit


def test_plan_auto_without_systemd_falls_back_and_says_why(no_systemd):
    plan = U.plan(_cfg("auto"), owner="w", item="T")
    assert plan.unit == "" and not plan.refusal
    assert "systemd" in plan.fallback


def test_plan_required_without_systemd_refuses_instead_of_falling_back(no_systemd):
    plan = U.plan(_cfg("required"), owner="w", item="T")
    assert plan.unit == "" and "systemd" in plan.refusal


def test_a_name_already_loaded_is_not_reused(fake_systemd, monkeypatch):
    _log, taken = fake_systemd
    first = iter(["tok1", "tok2"])
    monkeypatch.setattr(U, "_token", lambda: next(first))
    taken.write_text(f"{U.unit_name('w', 'T', token='tok1')}\n", encoding="utf-8")
    plan = U.plan(_cfg("auto"), owner="w", item="T")
    assert plan.unit.endswith("tok2"), "a loaded unit name was reused"


def test_every_name_taken_falls_back_in_auto_and_refuses_in_required(fake_systemd, monkeypatch):
    _log, taken = fake_systemd
    monkeypatch.setattr(U, "_token", lambda: "same")
    taken.write_text(f"{U.unit_name('w', 'T', token='same')}\n", encoding="utf-8")
    auto = U.plan(_cfg("auto"), owner="w", item="T")
    assert auto.unit == "" and "name" in auto.fallback
    req = U.plan(_cfg("required"), owner="w", item="T")
    assert req.unit == "" and req.refusal


def test_an_unknown_mode_reads_as_auto(fake_systemd):
    assert U.plan(_cfg("bogus"), owner="w", item="T").mode == "auto"


def test_a_launched_job_runs_in_the_named_scope_and_says_so(fake_systemd, tmp_path):
    log_file, _taken = fake_systemd
    plan = U.plan(_cfg("auto"), owner="w", item="T", resume="ddflow job list")
    out = tmp_path / "j.log"
    pid = J.launch("echo hello; exit 4", tmp_path, out, plan=plan)
    assert _wait(lambda: J.status(_job(pid, out)).state != "running")
    st = J.status(_job(pid, out))
    assert st.state == "exited" and st.exit_code == 4
    text = out.read_text(encoding="utf-8")
    assert f"ddflow-job-unit: {plan.unit}" in text and "hello" in text
    calls = log_file.read_text(encoding="utf-8").splitlines()
    launch = [
        c for c in calls if f"--unit={plan.unit} " in c + " " and "true" not in c.split("--")[-1]
    ]
    assert launch, calls
    assert "--user --scope" in launch[-1] and "--collect" in launch[-1]
    assert J.unit_of(str(out)) == plan.unit


def test_a_running_job_names_its_unit_and_how_to_stop_it(fake_systemd, tmp_path):
    plan = U.plan(_cfg("auto"), owner="w", item="T")
    out = tmp_path / "j.log"
    pid = J.launch("sleep 30", tmp_path, out, plan=plan)
    try:
        assert _wait(lambda: "ddflow-job-unit" in out.read_text(encoding="utf-8"))
        st = J.status(_job(pid, out))
        assert st.state == "running" and plan.unit in st.detail
        assert f"systemctl --user stop {plan.unit}.scope" in st.detail
    finally:
        os.kill(pid, signal.SIGKILL)  # the pid this test started, nothing else


def test_the_fallback_launch_runs_the_job_and_records_that_no_unit_was_used(no_systemd, tmp_path):
    plan = U.plan(_cfg("auto"), owner="w", item="T")
    out = tmp_path / "j.log"
    pid = J.launch("echo plain", tmp_path, out, plan=plan)
    assert _wait(lambda: J.status(_job(pid, out)).state == "exited")
    text = out.read_text(encoding="utf-8")
    assert "plain" in text and "ddflow-job-unit: none" in text
    assert J.unit_of(str(out)) == ""


def test_no_plan_is_the_legacy_launch_byte_for_byte(tmp_path):
    out = tmp_path / "j.log"
    pid = J.launch("echo legacy", tmp_path, out)
    assert _wait(lambda: J.status(_job(pid, out)).state == "exited")
    assert out.read_text(encoding="utf-8").startswith("legacy\n")
    assert "ddflow-job-unit" not in out.read_text(encoding="utf-8")


def test_a_stop_signal_parks_the_job_and_the_log_names_the_resume_command(fake_systemd, tmp_path):
    plan = U.plan(_cfg("auto"), owner="w", item="T", resume="ddflow spawn status lane-9")
    out = tmp_path / "j.log"
    pid = J.launch("echo started; sleep 20", tmp_path, out, plan=plan)
    assert _wait(lambda: "started" in out.read_text(encoding="utf-8"))
    os.kill(pid, signal.SIGTERM)  # the wrapper this test launched: what a unit stop sends
    assert _wait(lambda: not J.alive(pid)), "the parked job did not end"
    text = out.read_text(encoding="utf-8")
    assert "ddflow-job-parked:" in text and "SIGTERM" in text
    assert "resume: ddflow spawn status lane-9" in text
    st = J.status(_job(pid, out))
    assert st.state == "exited" and st.exit_code == 143
    assert "parked" in st.detail and "ddflow spawn status lane-9" in st.detail


def test_park_off_leaves_no_park_line(fake_systemd, tmp_path):
    plan = U.plan(_cfg("auto", park=False), owner="w", item="T")
    out = tmp_path / "j.log"
    pid = J.launch("echo started; sleep 20", tmp_path, out, plan=plan)
    assert _wait(lambda: "started" in out.read_text(encoding="utf-8"))
    os.kill(pid, signal.SIGTERM)
    assert _wait(lambda: not J.alive(pid))
    assert "ddflow-job-parked" not in out.read_text(encoding="utf-8")


def test_a_resume_text_with_quotes_cannot_break_out_of_the_wrapper(fake_systemd, tmp_path):
    evil = "x'; echo PWNED > " + str(tmp_path / "pwn") + "; echo '"
    plan = U.plan(_cfg("auto"), owner="w", item="T", resume=evil)
    out = tmp_path / "j.log"
    pid = J.launch("echo up; sleep 20", tmp_path, out, plan=plan)
    assert _wait(lambda: "up" in out.read_text(encoding="utf-8"))
    os.kill(pid, signal.SIGTERM)
    assert _wait(lambda: not J.alive(pid))
    assert not (tmp_path / "pwn").exists()
    assert "PWNED" not in out.read_text(encoding="utf-8").replace(evil, "")


def test_job_detach_through_the_api_carries_the_unit(fake_systemd, repo, monkeypatch):
    from ddflow.api import jobs as AJ

    monkeypatch.setenv("DDFLOW_LANES_JOB_UNIT", "auto")
    out = AJ.job_detach(repo, "", "echo via-api", agent="w", resume="ddflow job list")
    assert out.exit == 0, out.reason
    unit = out.data["unit"]
    assert unit.startswith(U.PREFIX)
    log = Path(out.data["log"])
    assert _wait(lambda: "via-api" in log.read_text(encoding="utf-8"))
    assert J.unit_of(str(log)) == unit


def test_job_detach_with_the_knob_off_starts_no_unit(fake_systemd, repo, monkeypatch):
    from ddflow.api import jobs as AJ

    monkeypatch.setenv("DDFLOW_LANES_JOB_UNIT", "off")
    out = AJ.job_detach(repo, "", "echo no-unit", agent="w")
    assert out.exit == 0 and out.data["unit"] == ""
    assert fake_systemd[0].read_text(encoding="utf-8") == ""


def test_job_detach_required_without_systemd_is_refused_and_starts_nothing(
    no_systemd, repo, monkeypatch
):
    from ddflow.api import jobs as AJ

    monkeypatch.setenv("DDFLOW_LANES_JOB_UNIT", "required")
    out = AJ.job_detach(repo, "", "echo never", agent="w")
    assert out.exit != 0 and "systemd" in out.reason


def test_the_suite_never_reaches_the_hosts_user_manager():
    """The autouse guard in tests/conftest.py: the knob defaults to off under pytest, so the many
    tests that start jobs never create a real scope. Tests that want a unit use the fakes."""
    assert os.environ.get("DDFLOW_LANES_JOB_UNIT") == "off"
    assert sys.platform  # keeps the import honest on every platform


def test_the_knobs_default_to_a_unit_and_a_park_record():
    cfg = Config()
    assert cfg.lanes.job_unit == "auto" and cfg.lanes.job_park is True


def test_a_stop_after_the_command_ended_writes_no_park_line(fake_systemd, tmp_path):
    """The window between the command's exit and the wrapper's own: a TERM landing there must
    not report a job that finished by itself as parked. The wrapper's park function is run with
    the finished state set (`fin`, the command's code in `rc`), exactly what the trap sees."""
    import subprocess

    plan = U.plan(_cfg("auto"), owner="w", item="T")
    script = J._wrapped_planned("true", plan)
    fn = "park() {" + script.split("park() {")[1].split("\n}\n")[0] + "\n}\n"
    done = subprocess.run(
        ["/bin/sh", "-c", fn + "fin=1; rc=7; park TERM"], capture_output=True, text=True, timeout=20
    )
    assert done.returncode == 7, done
    assert J.PARK_MARK not in done.stdout and f"{J.EXIT_MARK} 7" in done.stdout, done.stdout
    # and when the command is still running, the same function does park it
    live = subprocess.run(
        ["/bin/sh", "-c", fn + "c=; park TERM"], capture_output=True, text=True, timeout=20
    )
    assert J.PARK_MARK in live.stdout and live.returncode == 143, live


def test_a_very_long_resume_text_is_cut_so_the_park_line_stays_readable(fake_systemd, tmp_path):
    plan = U.plan(_cfg("auto"), owner="w", item="T", resume="r" * 10_000)
    assert len(plan.resume) == U.RESUME_MAX
    out = tmp_path / "j.log"
    pid = J.launch("echo up; sleep 20", tmp_path, out, plan=plan)
    assert _wait(lambda: "up" in out.read_text(encoding="utf-8"))
    os.kill(pid, signal.SIGTERM)
    assert _wait(lambda: not J.alive(pid))
    assert J.logged_park(str(out)).endswith("r" * U.RESUME_MAX)
