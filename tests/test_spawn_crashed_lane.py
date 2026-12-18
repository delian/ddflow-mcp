"""Bd32f14f505: no crash may leave a spawned lane that neither `spawn stop` nor `spawn resume`
takes. A refused or raising claim rolls a resume back; a lane that never recorded a supervisor
(`starting`, pid 0, past the start grace) is settled by `spawn stop`; a resumed run that died is
given its own end. Only fake agents and fake pids run, in temporary repositories."""

# ruff: noqa: F811  (the `proj` fixture is imported from the resume tests, then requested)
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_spawn_resume import (  # noqa: F401
    _clean_env,
    _ended,
    _lease,
    _run_to_end,
    _starts,
    proj,
    spawn,
)
from test_spawn_stop import _ended as _ends

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api import spawn_run as SR
from ddflow.api import spawn_settle as SET
from ddflow.infra.log import EventLog
from ddflow.services import jobs as J
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import registry as REG

DEAD = 900_001  # a fake pid no process has
LONG_AGO = 120.0  # past the start grace


def _latest(repo: Path, lane: str) -> dict:
    """The lane's newest `lane.ended` payload, across every writer's shard."""
    return EN.ended_by_lane(EventLog(repo, "t").read_all())[lane][1]


def _stuck(repo: Path, lane: str, monkeypatch, **more) -> None:
    """The state a crashed `spawn resume` left (`starting`, no supervisor, no agent), seen after
    the start grace: the clock moves on, so the admission stays later than the previous end."""
    REG.update(
        repo, lane, state=REG.STARTING, supervisor_pid=0, supervisor_start="", lane_pid=0,
        ended_at=0.0, started_at=CLOCK.wall(), session="s-77", **more,
    )  # fmt: skip
    wall = CLOCK.wall
    monkeypatch.setattr(CLOCK, "wall", lambda: wall() + LONG_AGO)


def test_a_refused_claim_rolls_the_resume_back_without_a_traceback(proj, tmp_path):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane).to_dict()
    assert run_cli(proj, "release", "X-1", agent=lane)[0] == 0  # merged: the lease is gone
    assert run_cli(proj, "block", "X-1", "--reason", "awaiting the operator")[0] == 0
    code, _got, raw = spawn(proj, "resume", lane)
    assert code == 3 and "claim was refused" in raw and "Traceback" not in raw, raw
    assert REG.read(proj, lane).to_dict() == before
    assert len(_starts(tmp_path)) == 1


def test_a_claim_that_raises_rolls_the_resume_back(proj, monkeypatch):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane).to_dict()

    def busy(*a, **k):
        raise TimeoutError("events.lock busy")

    monkeypatch.setattr(SR, "claim", busy)
    with pytest.raises(TimeoutError):
        SR.resume(proj, lane, agent="master")
    assert REG.read(proj, lane).to_dict() == before


def test_stop_settles_a_resume_that_never_started_and_resume_then_runs(proj, tmp_path, monkeypatch):
    lane = _run_to_end(proj)
    _stuck(proj, lane, monkeypatch, resumes=1)
    out = SR.resume(proj, lane, agent="master")
    assert out.exit == 3 and f"ddflow spawn stop {lane}" in out.reason, out.reason
    got = SR.status(proj, lane, "master").data["lane"]
    assert got["state"] == "gone" and got["next"] == f"ddflow spawn stop {lane}"
    out = SR.stop(proj, lane, "master")
    assert out.exit == 0, out.reason
    e = REG.read(proj, lane)
    assert e.state == REG.FAILED and e.resumes == 0, "an attempt that ran nothing is not counted"
    end = _latest(proj, lane)
    assert len(_ends(proj, lane)) == 2
    assert end["class"] == "launch_failed" and end["session"] == "s-77"
    out = SR.resume(proj, lane, agent="master")
    assert out.exit == 0, out.reason
    wait_until(lambda: len(_starts(tmp_path)) == 2 and _ended(proj, lane), scaled(60))
    assert len(_starts(tmp_path)) == 2


def test_stop_settles_a_first_run_that_never_started_and_frees_the_item(proj):
    """A `spawn --run` whose claim crashed: a reservation with no worktree and no supervisor."""
    REG.write(
        REG.Entry(
            lane="early-1", repo=str(proj), item="X-1", holder="early-1", template="cl",
            state=REG.STARTING, started_at=CLOCK.wall() - LONG_AGO,
        )
    )  # fmt: skip
    assert run_cli(proj, "claim", "X-1", agent="early-1")[0] == 0
    code, _got, raw = spawn(proj, "stop", "early-1")
    assert code == 0, raw
    assert REG.read(proj, "early-1").state == REG.FAILED and _lease(proj) == {}
    assert [e["class"] for e in _ends(proj, "early-1")] == ["launch_failed"]


def test_stop_queues_rather_than_settles_while_the_supervisor_job_still_runs(proj, monkeypatch):
    lane = _run_to_end(proj)
    admitted = REG.read(proj, lane).started_at  # before the job that was to run its supervisor
    _stuck(proj, lane, monkeypatch)
    REG.update(proj, lane, started_at=admitted)
    monkeypatch.setattr(J, "alive", lambda pid: True)  # the launched job has not died
    out = SR.stop(proj, lane, "master")
    assert out.exit == 0 and out.data["lane"]["queued"] is True, out.reason
    assert REG.read(proj, lane).state == REG.STARTING and len(_ends(proj, lane)) == 1
    assert REG.stop_requested(proj, lane)


def test_a_resumed_run_that_died_gets_its_own_end_record(proj, monkeypatch):
    lane = _run_to_end(proj)
    REG.update(
        proj, lane, state=REG.RUNNING, supervisor_pid=DEAD, supervisor_start="1", lane_pid=DEAD,
        ended_at=0.0, started_at=CLOCK.wall(), resumes=1,
    )  # fmt: skip
    monkeypatch.setattr(J, "alive", lambda pid: False)
    out = SR.stop(proj, lane, "t")
    assert out.exit == 0, out.reason
    assert len(_ends(proj, lane)) == 2
    assert REG.read(proj, lane).resumes == 1, "a run whose supervisor registered is counted"


def test_a_dead_resumed_runs_end_counts_only_its_own_events(proj, monkeypatch):
    lane = _run_to_end(proj)  # its stream reported 42 tokens
    REG.update(
        proj, lane, state=REG.RUNNING, supervisor_pid=DEAD, supervisor_start="1", lane_pid=DEAD,
        ended_at=0.0, started_at=CLOCK.wall(),
        events_offset=REG.events_path(proj, lane).stat().st_size,
    )  # fmt: skip
    row = {"seq": 1, "event": "usage", "fields": {"tokens": 7}}
    REG.append_event(proj, lane, row, max_bytes=10**6)
    monkeypatch.setattr(J, "alive", lambda pid: False)
    out = SR.stop(proj, lane, "t")
    assert out.exit == 0, out.reason
    assert _latest(proj, lane)["tokens"] == {"total": 7}


def test_a_resume_settled_during_a_slow_claim_starts_nothing(proj, tmp_path, monkeypatch):
    lane = _run_to_end(proj)
    real = SR.claim

    def slow(*a, **k):
        got = real(*a, **k)
        REG.update(proj, lane, state=REG.FAILED, detail="settled meanwhile")
        return got

    monkeypatch.setattr(SR, "claim", slow)
    out = SR.resume(proj, lane, agent="master")
    assert out.exit == 3 and "changed" in out.reason, out.reason
    assert REG.read(proj, lane).state == REG.FAILED and len(_starts(tmp_path)) == 1


def test_a_run_settled_during_a_slow_claim_starts_nothing(proj, tmp_path, monkeypatch):
    real = SR.claim

    def slow(*a, **k):
        got = real(*a, **k)
        REG.update(proj, k["agent"], state=REG.FAILED, detail="settled meanwhile")
        return got

    monkeypatch.setattr(SR, "claim", slow)
    out = SR.run(proj, template="cl", item="X-1", agent="master")
    assert out.exit == 3 and "changed" in out.reason, out.reason
    assert _starts(tmp_path) == [] and _lease(proj) == {}


def test_a_second_settle_of_a_never_started_run_writes_no_second_end(proj, monkeypatch):
    """A settler that died between writing the end and marking the entry: the retry only marks."""
    lane = _run_to_end(proj)
    _stuck(proj, lane, monkeypatch)
    stuck = REG.read(proj, lane).to_dict()
    assert SR.stop(proj, lane, "master").exit == 0
    REG.update(proj, lane, state=REG.STARTING, resumes=stuck["resumes"], ended_at=0.0)
    monkeypatch.setattr(J, "alive", lambda pid: False)
    assert SR.stop(proj, lane, "master").exit == 0
    assert len(_ends(proj, lane)) == 2 and REG.read(proj, lane).state == REG.FAILED


def test_a_live_orphaned_agent_is_named_as_the_persons_step(proj, monkeypatch):
    lane = _run_to_end(proj)
    REG.update(
        proj, lane, state=REG.RUNNING, supervisor_pid=DEAD, supervisor_start="1",
        lane_pid=DEAD + 1, ended_at=0.0,
    )  # fmt: skip
    monkeypatch.setattr(J, "alive", lambda pid: pid == DEAD + 1)
    out = SR.resume(proj, lane, agent="master")
    assert out.exit == 3 and "a person ends that process" in out.reason, out.reason


def test_a_failed_admission_write_after_the_claim_rolls_the_resume_back(proj, monkeypatch):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane).to_dict()
    real = REG.update_if_current
    calls = []

    def full_disk(*a, **k):
        calls.append(a)
        if len(calls) == 2:  # the admission, then the refresh after the claim
            raise OSError("no space left")
        return real(*a, **k)

    monkeypatch.setattr(REG, "update_if_current", full_disk)
    with pytest.raises(OSError, match="no space"):
        SR.resume(proj, lane, agent="master")
    assert REG.read(proj, lane).to_dict() == before and _lease(proj) == {}


def test_the_claim_is_freed_before_another_resume_can_be_admitted(proj, monkeypatch):
    """Freed any later, a resume admitted in between would lose its new claim."""
    lane = _run_to_end(proj)
    _stuck(proj, lane, monkeypatch)
    blocked = []
    others = []
    real = SET.free

    def spy(*a):
        entry = REG.read(proj, lane)
        other = threading.Thread(
            target=REG.update_if_current, args=(proj, lane, entry), kwargs={"detail": "admitted"}
        )
        other.start()
        other.join(0.5)
        blocked.append(other.is_alive())  # it waits for the lane lock this settle holds
        others.append(other)
        return real(*a)

    monkeypatch.setattr(SET, "free", spy)
    assert SR.stop(proj, lane, "master").exit == 0
    assert blocked == [True] and _lease(proj) == {}
    others[0].join(scaled(10))


def test_a_rollback_that_cannot_write_keeps_the_claim(proj, monkeypatch):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane)
    admitted = REG.update(proj, lane, state=REG.STARTING)
    lease = _lease(proj)
    assert lease["holder"] == lane

    def full_disk(*a, **k):
        raise OSError("no space left")

    monkeypatch.setattr(REG, "write", full_disk)
    with pytest.raises(OSError):
        SR._roll_back(proj, before, admitted, lane)
    assert _lease(proj) == lease


def test_a_failed_admission_of_an_overtaken_resume_keeps_the_newer_runs_claim(proj, monkeypatch):
    """Settled and re-admitted while the write was failing: that claim is no longer this call's."""
    lane = _run_to_end(proj)
    real = REG.update_if_current
    calls = []

    def overtaken(*a, **k):
        calls.append(a)
        if len(calls) == 2:  # another resume owns the entry now, then this write fails
            REG.update(proj, lane, detail="a newer resume")
            raise OSError("no space left")
        return real(*a, **k)

    monkeypatch.setattr(REG, "update_if_current", overtaken)
    with pytest.raises(OSError, match="no space"):
        SR.resume(proj, lane, agent="master")
    assert REG.read(proj, lane).detail == "a newer resume" and _lease(proj)["holder"] == lane


def test_a_rollback_that_cannot_write_keeps_the_queued_stop(proj, monkeypatch):
    lane = _run_to_end(proj)
    before = REG.read(proj, lane)
    admitted = REG.update(proj, lane, state=REG.STARTING)
    assert REG.request_stop(proj, lane)

    def full_disk(*a, **k):
        raise OSError("no space left")

    monkeypatch.setattr(REG, "write", full_disk)
    with pytest.raises(OSError):
        SR._roll_back(proj, before, admitted)
    assert REG.stop_requested(proj, lane)
