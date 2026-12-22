"""A headless lane that ends its turn while its own detached job runs is resumed when the job ends
(LN-headless-resume-on-job-end). Fake lane + fake job: the lane ends, the job ends, the session is
resumed ONCE with the job's result; the job is never killed; a job that outlives the bound leaves
`needs-resume` naming it."""

from __future__ import annotations

import subprocess
import sys

import pytest
from conftest import run_cli

from ddflow.api import spawn_supervise as SS
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services.jobs import EXIT_MARK
from ddflow.services.lanes import jobwait as JW
from ddflow.services.lanes import registry as REG


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    return repo


def _lane(repo) -> REG.Entry:
    e = REG.Entry(lane="L1", repo=str(repo), item="T1", template="cl", holder="L1",
                  state=REG.ENDED, started_at=1.0)  # fmt: skip
    REG.write(e)
    return e


def _job(repo, seconds: float, log, command: str = "ddflow ci run", role: str = ""):
    """The lane's own detached job: a real short process recorded under the lane's identity."""
    log_path = repo / "job.log"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import time; time.sleep({seconds}); print('ci green'); print({EXIT_MARK!r} + ' 0')",
        ],
        stdout=log_path.open("w"),
    )
    from ddflow.services import jobs as J

    EventLog(repo, "L1").append(
        "job.started", "J1",
        {"item": "T1", "command": command, "pid": proc.pid, "host": J.host(),
         "proc_start": J.proc_start(proc.pid), "log": str(log_path), "cwd": str(repo),
         **({"role": role} if role else {})},
    )  # fmt: skip
    return proc


def _cfg(**knobs) -> Config:
    c = Config()
    for k, v in knobs.items():
        setattr(c.lanes, k, v)
    return c


def test_the_lane_ends_the_job_ends_and_the_session_resumes_once(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 1.5, proj / "job.log")
    calls: list[dict] = []

    def fake_resume(repo, lane, task="", agent=""):
        calls.append({"lane": lane, "task": task, "agent": agent})
        return type("R", (), {"exit": 0, "reason": ""})()

    monkeypatch.setattr(SS.spawn_run, "resume", fake_resume)
    handled = SS.job_follow_up(
        proj, "L1", e, _cfg(job_resume_wait_s=30, job_resume_poll_s=1), "unfinished"
    )
    proc.wait()
    assert handled is True
    assert len(calls) == 1 and calls[0]["lane"] == "L1" and calls[0]["agent"] == "L1"
    task = calls[0]["task"]
    assert "J1 exited 0" in task and "killed" not in task and "gone" not in task, task


def test_a_job_that_outlives_the_bound_is_reported_never_killed(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 4, proj / "job.log")
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("must not resume"))
    handled = SS.job_follow_up(
        proj, "L1", e, _cfg(job_resume_wait_s=1, job_resume_poll_s=1), "unfinished"
    )
    assert handled is True
    assert proc.poll() is None, "the job must keep running"
    detail = REG.read(proj, "L1").detail
    assert "needs-resume" in detail and "J1" in detail and "spawn resume L1" in detail, detail
    proc.wait()


def test_no_job_means_nothing_is_handled(proj):
    e = _lane(proj)
    assert (
        SS.job_follow_up(
            proj, "L1", e, _cfg(job_resume_wait_s=5, job_resume_poll_s=1), "unfinished"
        )
        is False
    )


def test_wait_zero_reports_needs_resume_without_waiting(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 3, proj / "job.log")
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("must not resume"))
    assert (
        SS.job_follow_up(
            proj, "L1", e, _cfg(job_resume_wait_s=0, job_resume_poll_s=1), "unfinished"
        )
        is True
    )
    assert "needs-resume" in REG.read(proj, "L1").detail
    proc.wait()


def test_own_live_jobs_ignores_ended_other_holders_and_the_supervisor(proj):
    from ddflow.core.model import fold

    _job(proj, 0.2, proj / "job.log").wait()
    st = fold(EventLog(proj, "L1").read_all())
    assert JW.own_live_jobs(st.jobs, "T1", "L1") == []  # exited: not live


def test_an_answered_ask_is_delivered_before_the_job_wait(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 3, proj / "job.log")
    seen: list[str] = []
    monkeypatch.setattr(SS.ask_wake, "after_end", lambda *_a: seen.append("ask") or True)
    monkeypatch.setattr(SS, "job_follow_up", lambda *_a: seen.append("job") or True)
    SS._follow_up(proj, "L1", e, {}, [], _cfg())
    assert seen == ["ask"], seen  # the answer resumed the lane: the job wait never ran
    proc.wait()


def test_an_operator_stop_is_never_resumed_on_a_job_end(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 1.5, proj / "job.log")
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("must not resume"))
    cfg = _cfg(job_resume_wait_s=30, job_resume_poll_s=1)
    for klass in ("operator_stopped", "budget_stopped", "crash", ""):  # not in the default list
        assert SS.job_follow_up(proj, "L1", e, cfg, klass) is False
    assert REG.read(proj, "L1").detail == ""
    proc.wait()


def test_a_resumed_lanes_own_supervisor_job_is_not_waited_for(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 3, proj / "job.log", role=JW.SUPERVISOR_ROLE)
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("must not resume"))
    cfg = _cfg(job_resume_wait_s=30, job_resume_poll_s=1)
    assert SS.job_follow_up(proj, "L1", e, cfg, "unfinished") is False
    assert proc.poll() is None  # and the process was never touched
    proc.wait(timeout=30)


def test_the_lane_launcher_tags_the_supervisor_job_and_the_tag_survives_the_log(proj, monkeypatch):
    from ddflow.api import jobs as AJ
    from ddflow.api import spawn_run as SR
    from ddflow.core.model import fold

    seen: dict = {}
    monkeypatch.setattr(SR, "job_detach", lambda *a, **k: seen.update(k) or "launched")
    e = _lane(proj)
    assert SR._detached(proj, e, "caller") == "launched"
    assert seen["role"] == JW.SUPERVISOR_ROLE
    monkeypatch.setattr(AJ, "_launch", lambda *a, **k: (1, type("P", (), {"unit": ""})()))
    out = AJ.job_detach(proj, "T1", "sleep 1", agent="L1", role=JW.SUPERVISOR_ROLE)
    jobs = fold(EventLog(proj, "L1").read_all()).jobs
    assert jobs[out.data["id"]].role == JW.SUPERVISOR_ROLE


def test_a_job_that_only_mentions_the_supervisor_module_is_waited_for(proj, monkeypatch):
    e = _lane(proj)
    cmd = f"echo -m {SS.spawn_run.SUPERVISOR}"  # looks like the supervisor, is not tagged as one
    proc = _job(proj, 1.5, proj / "job.log", command=cmd)
    calls: list[str] = []
    monkeypatch.setattr(
        SS.spawn_run, "resume", lambda *a, **k: calls.append("r") or type("R", (), {"exit": 0})()
    )
    assert SS.job_follow_up(
        proj, "L1", e, _cfg(job_resume_wait_s=30, job_resume_poll_s=1), "unfinished"
    )
    assert calls == ["r"]
    proc.wait()


def test_a_newer_run_taking_the_lane_while_waiting_abandons_the_follow_up(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 3, proj / "job.log")
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("stale: no resume"))
    real = SS.CLOCK.sleep

    def sleep_then_new_run(s):
        real(s)
        now = REG.read(proj, "L1")
        now.resumes += 1  # an operator resumed the lane meanwhile
        REG.write(now)

    monkeypatch.setattr(SS.CLOCK, "sleep", sleep_then_new_run)
    cfg = _cfg(job_resume_wait_s=30, job_resume_poll_s=1)
    assert SS.job_follow_up(proj, "L1", e, cfg, "unfinished") is True
    assert "needs-resume" not in REG.read(proj, "L1").detail
    proc.wait()


def test_the_wait_never_sleeps_past_its_bound(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 3, proj / "job.log")
    slept: list[float] = []
    monkeypatch.setattr(SS.CLOCK, "sleep", slept.append)
    monkeypatch.setattr(SS.spawn_run, "resume", lambda *a, **k: pytest.fail("must not resume"))
    cfg = _cfg(job_resume_wait_s=2, job_resume_poll_s=10)
    assert SS.job_follow_up(proj, "L1", e, cfg, "unfinished") is True
    assert slept == [2.0]
    assert "needs-resume" in REG.read(proj, "L1").detail
    proc.wait()


def test_the_supervisor_recording_its_pid_after_the_entry_was_read_is_the_same_run(
    proj, monkeypatch
):
    e = _lane(proj)  # ``e`` predates the pid write, as in supervise()
    now = REG.read(proj, "L1")
    now.supervisor_pid = 4242
    REG.write(now)
    proc = _job(proj, 1.5, proj / "job.log")
    calls: list[str] = []
    monkeypatch.setattr(
        SS.spawn_run, "resume", lambda *a, **k: calls.append("r") or type("R", (), {"exit": 0})()
    )
    assert SS.job_follow_up(
        proj, "L1", e, _cfg(job_resume_wait_s=30, job_resume_poll_s=1), "unfinished"
    )
    assert calls == ["r"]
    proc.wait()


def test_the_end_classes_that_resume_are_a_knob(proj, monkeypatch):
    e = _lane(proj)
    proc = _job(proj, 1.5, proj / "job.log")
    calls: list[str] = []
    monkeypatch.setattr(
        SS.spawn_run, "resume", lambda *a, **k: calls.append("r") or type("R", (), {"exit": 0})()
    )
    off = _cfg(job_resume_wait_s=30, job_resume_poll_s=1, job_resume_ends=[])
    assert (
        SS.job_follow_up(proj, "L1", e, off, "unfinished") is False
    )  # the default class, unlisted
    on = _cfg(job_resume_wait_s=30, job_resume_poll_s=1, job_resume_ends=["unfinished"])
    assert SS.job_follow_up(proj, "L1", e, on, "unfinished") is True  # the same class, listed
    assert calls == ["r"]
    proc.wait()


def test_a_follow_up_that_lost_its_run_never_writes_the_newer_runs_detail(proj):
    e = _lane(proj)
    newer = REG.read(proj, "L1")
    newer.resumes += 1
    newer.detail = "running"
    REG.write(newer)
    assert SS._note(proj, "L1", e, "needs-resume: stale") is False
    assert REG.read(proj, "L1").detail == "running"
    assert SS._note(proj, "L1", REG.read(proj, "L1"), "fresh") is True
    assert REG.read(proj, "L1").detail == "fresh"


def test_a_job_that_ended_just_after_the_lane_ended_still_resumes_it(proj, monkeypatch):
    import time

    e = _lane(proj)
    now = REG.read(proj, "L1")
    now.ended_at = time.time() - 5
    REG.write(now)
    proc = _job(proj, 0.2, proj / "job.log")
    proc.wait()
    EventLog(proj, "L1").append("job.ended", "J1", {"exit_code": 0})
    calls: list[str] = []
    monkeypatch.setattr(
        SS.spawn_run,
        "resume",
        lambda *a, **k: calls.append(k["task"]) or type("R", (), {"exit": 0})(),
    )
    cfg = _cfg(job_resume_wait_s=30, job_resume_poll_s=1)
    assert SS.job_follow_up(proj, "L1", e, cfg, "unfinished") is True
    assert len(calls) == 1 and "J1" in calls[0]


def test_the_wait_bound_rejects_a_non_finite_value():
    from ddflow.config_sections.lanes import _whole

    assert _whole(float("inf")) != ""


def test_a_busy_registry_lock_is_reported_not_written_around(proj, monkeypatch):
    e = _lane(proj)

    class Busy:
        def __enter__(self):
            raise REG.LockTimeout("lane", 1.0)

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(REG, "locked", lambda *a, **k: Busy())
    assert SS._note(proj, "L1", e, "needs-resume: job J1") is False  # never an unlocked write
    assert REG.read(proj, "L1").detail == ""
    proc = _job(proj, 1.5, proj / "job.log")
    off = _cfg(job_resume_wait_s=0, job_resume_poll_s=1)
    # the needs-resume note could not be written: the follow-up is not claimed (re-offer runs)
    assert SS.job_follow_up(proj, "L1", e, off, "unfinished") is False
    proc.wait()


def test_the_poll_interval_knob_rejects_zero():
    from ddflow.config_sections.lanes import _positive

    assert _positive(0) != "" and _positive(1) == ""
