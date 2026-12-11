"""B9026090c5d: a lane end is not lost to append-lock contention, and a lane whose supervisor and
agent are both dead is settled by `spawn stop` from its stream. Fake processes only."""

# ruff: noqa: F811  (the `proj` fixture is imported from the run tests, then requested)
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_spawn_run import _cfg, _clean_env, proj  # noqa: F401
from test_spawn_stop import _ended

from ddflow.api import spawn_run as SR
from ddflow.api import spawn_settle as SET
from ddflow.config import Config
from ddflow.services import jobs as J
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import stop as ST


def _flaky(fails: int):
    calls: list[tuple] = []

    def append(kind, subject, data):
        calls.append((kind, subject))
        if len(calls) <= fails:
            raise TimeoutError("could not acquire events.lock")

    return append, calls


def _rec(append, **kw):
    cfg = Config()
    return EN.record(
        append, cfg, lane="l-1", item="X-1", status=NS(state="exited", exit_code=0), **kw
    )


def test_the_end_record_is_retried_when_the_log_lock_times_out():
    append, calls = _flaky(2)
    sleeps: list[float] = []
    data = _rec(append, sleep=sleeps.append)
    assert data is not None and len(calls) == 3
    assert len(sleeps) == 2 and all(s > 0 for s in sleeps)


def test_the_end_record_retry_is_bounded_then_raises():
    append, calls = _flaky(10_000)
    with pytest.raises(TimeoutError):
        _rec(append, sleep=lambda s: None)
    assert 1 < len(calls) <= Config().lanes.end_append_attempts


def test_judge_settles_a_lane_whose_supervisor_and_agent_are_both_gone():
    e = REG.Entry(
        lane="l-1", repo="/r", state=REG.RUNNING, supervisor_pid=7, supervisor_start="99",
        lane_pid=8,
    )  # fmt: skip
    v = ST.judge("l-1", e, supervisor_alive=False, agent_alive=False)
    assert v.ok and v.settle and v.pid == 0
    v = ST.judge("l-1", e, supervisor_alive=False, agent_alive=True)
    assert not v.ok and v.code == "gone"


DEAD, LIVE = 900_001, 900_002  # fake pids: only LIVE answers the liveness probe


@pytest.fixture(autouse=True)
def _fake_liveness(monkeypatch):
    """No real process: the liveness probe every registry and stop check shares is a fake."""
    monkeypatch.setattr(J, "alive", lambda pid: pid == LIVE)


def _dead_pid() -> int:
    return DEAD


def test_spawn_stop_settles_an_orphaned_lane_from_its_stream(proj):
    from ddflow.services.spawn import resume as RSM

    dead = _dead_pid()
    REG.write(
        REG.Entry(
            lane="orph-1", repo=str(proj), item="X-1", state=REG.RUNNING, supervisor_pid=dead,
            supervisor_start="1", lane_pid=dead, started_at=1.0, harness="kilo",
        )
    )  # fmt: skip
    for seq, (ev, fields) in enumerate(
        [("started", {"session": "ses-9"}), ("usage", {"cost": 0, "tokens": 5}), ("settled", {})]
    ):
        REG.append_event(
            proj, "orph-1", {"seq": seq, "event": ev, "fields": fields}, max_bytes=10**6
        )
    assert not J.alive(dead)
    st = SR.status(proj, "orph-1", "t")
    assert "ddflow spawn stop orph-1" in st.data["lane"]["next"]  # surfaced where an operator reads
    out = SR.stop(proj, "orph-1", "t")
    assert out.exit == 0, out.reason
    e = REG.read(proj, "orph-1")
    assert e.state == REG.ENDED and e.session == "ses-9" and e.ended_at > 0
    ended = _ended(proj, "orph-1")
    assert len(ended) == 1 and ended[0]["session"] == "ses-9" and ended[0]["tokens"] == {"total": 5}
    refs = RSM.refusals(
        "orph-1", e, ended[0], live=False, resume_flag="--resume", max_resumes=3,
        worktree_exists=True, harness_now="kilo",
    )  # fmt: skip
    assert refs == []
    out = SR.stop(proj, "orph-1", "t")  # idempotent: now an ended lane
    assert out.exit == 3 and len(_ended(proj, "orph-1")) == 1


def test_spawn_stop_does_not_settle_while_the_agent_still_runs(proj):
    REG.write(
        REG.Entry(
            lane="orph-2", repo=str(proj), item="X-1", state=REG.RUNNING,
            supervisor_pid=DEAD, supervisor_start="1", lane_pid=LIVE, started_at=1.0,
        )
    )  # fmt: skip
    out = SR.stop(proj, "orph-2", "t")
    assert out.exit == 3
    assert REG.read(proj, "orph-2").state == REG.RUNNING and not _ended(proj, "orph-2")


def test_settle_that_cannot_write_the_end_leaves_the_lane_unsettled_and_retryable(
    proj, monkeypatch
):
    dead = _dead_pid()
    REG.write(
        REG.Entry(
            lane="orph-3", repo=str(proj), item="X-1", state=REG.RUNNING, supervisor_pid=dead,
            supervisor_start="1", lane_pid=dead, started_at=1.0,
        )
    )  # fmt: skip

    def busy(*a, **k):
        raise TimeoutError("events.lock busy")

    monkeypatch.setattr(EN, "record", busy)
    out = SR.stop(proj, "orph-3", "t")
    assert out.exit != 0 and "unsettled" in out.reason
    assert REG.read(proj, "orph-3").state == REG.RUNNING  # a later `spawn stop` can try again


def test_two_stops_of_one_orphan_write_one_end(proj):
    from concurrent.futures import ThreadPoolExecutor

    dead = _dead_pid()
    REG.write(
        REG.Entry(
            lane="orph-4", repo=str(proj), item="X-1", state=REG.RUNNING, supervisor_pid=dead,
            supervisor_start="1", lane_pid=dead, started_at=1.0,
        )
    )  # fmt: skip
    with ThreadPoolExecutor(2) as ex:
        outs = list(ex.map(lambda _: SR.stop(proj, "orph-4", "t"), range(2)))
    assert len(_ended(proj, "orph-4")) == 1, [o.reason for o in outs]


def test_a_starting_lane_with_no_recorded_supervisor_is_queued_never_settled():
    e = REG.Entry(lane="l-2", repo="/r", state=REG.STARTING, supervisor_pid=0, lane_pid=0)
    v = ST.judge("l-2", e, supervisor_alive=False, starting=True, agent_alive=False)
    assert v.queued and not v.settle
    e = REG.Entry(lane="l-3", repo="/r", state=REG.RUNNING, supervisor_pid=7, supervisor_start="9")
    v = ST.judge("l-3", e, supervisor_alive=False, agent_alive=SET.agent_alive(e))
    assert not v.settle  # no agent pid recorded: counts as alive, nothing settled blindly


def test_a_resume_between_the_judgement_and_the_lock_is_not_settled(proj, monkeypatch):
    """The entry changes (a replacement run) after the stop judged it dead: no end is written."""
    REG.write(
        REG.Entry(
            lane="orph-5", repo=str(proj), item="X-1", state=REG.RUNNING,
            supervisor_pid=DEAD, supervisor_start="1", lane_pid=DEAD, started_at=1.0,
        )
    )  # fmt: skip
    stale = REG.read(proj, "orph-5")
    REG.update(proj, "orph-5", supervisor_pid=LIVE, lane_pid=LIVE)  # a new run took over
    out = SET.settle(proj, stale, "t")
    assert out.exit == 3 and out.reason.startswith("changed:") and not _ended(proj, "orph-5")
    assert REG.read(proj, "orph-5").state == REG.RUNNING


def test_the_listing_gives_an_unsettled_lane_its_recovery_call(proj):
    REG.write(
        REG.Entry(
            lane="orph-6", repo=str(proj), item="X-1", state=REG.RUNNING,
            supervisor_pid=DEAD, supervisor_start="1", lane_pid=DEAD, started_at=1.0,
        )
    )  # fmt: skip
    rows = SR.status(proj, "", "t").data["lane"]["lanes"]
    assert [r["next"] for r in rows if r["id"] == "orph-6"] == ["ddflow spawn stop orph-6"]


def test_the_retry_pause_is_capped_whatever_the_attempt_knob():
    append, _calls = _flaky(10_000)
    sleeps: list[float] = []
    with pytest.raises(TimeoutError):
        EN.append_retrying(append, "k", "s", {}, attempts=20, backoff_s=1.0, sleep=sleeps.append)
    assert len(sleeps) == 19 and max(sleeps) == 8.0
