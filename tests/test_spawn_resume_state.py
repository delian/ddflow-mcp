"""`spawn resume` and `spawn status` agree on whether a lane is running (LN-resume-state-truth).

`spawn resume` answered "still running" right after the lane ended while `status` then showed a
new supervisor. Both now read the lane through ONE judgement (`registry.truth`); a refusal names
the live pid and its age; and a lane whose supervisor exits between the first look and the
refusal is looked at again, so the call never refuses on a stale picture.
"""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.api import spawn_run as SR
from ddflow.services.lanes import registry as REG


def _entry(repo, **kw):
    e = REG.Entry(lane="L1", repo=str(repo), item="T1", template="cl", state=REG.RUNNING,
                  supervisor_pid=4242, started_at=1.0, **kw)  # fmt: skip
    REG.write(e)
    return e


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    return repo


def test_truth_is_one_judgement_for_status_and_resume(proj, monkeypatch):
    e = _entry(proj)
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: True)
    t = REG.truth(e, now=61.0)
    assert (t.state, t.live, t.pid, t.age_s) == ("running", True, 4242, 60.0)
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: False)
    t = REG.truth(e, now=61.0)
    assert (t.state, t.live) == ("gone", False)


def test_a_live_refusal_names_the_pid_and_its_age(proj, monkeypatch):
    _entry(proj)
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: True)
    out = SR.resume(proj, "L1")
    assert out.exit == 3, out
    refused = out.data["refused"][0]
    assert refused["code"] == "live"
    assert "4242" in refused["reason"] and "running for" in refused["reason"], refused


def test_a_supervisor_that_exits_between_the_looks_is_not_refused_as_live(proj, monkeypatch):
    _entry(proj)
    looks = iter([True, False, False, False, False])
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: next(looks, False))
    out = SR.resume(proj, "L1")
    codes = [r["code"] for r in out.data.get("refused", [])]
    assert "live" not in codes, codes
    # status now agrees with what resume saw: the supervisor is gone, not running
    assert SR.status(proj, "L1").data["lane"]["state"] == "gone"


def test_status_reports_one_probe_not_two(proj, monkeypatch):
    _entry(proj)
    looks = iter([True, False, False, False])
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: next(looks, False))
    lane = SR.status(proj, "L1").data["lane"]
    assert (lane["state"], lane["supervisor_alive"]) == ("running", True), (
        lane
    )  # a double probe says gone


def test_a_lane_removed_between_the_looks_is_not_refused_as_live(proj, monkeypatch):
    e = _entry(proj)
    reads = iter([e, None])
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: True)
    monkeypatch.setattr(REG, "read", lambda *_a, **_k: next(reads, None))
    out = SR.resume(proj, "L1")
    assert out.exit == 1 and "entry is gone" in out.reason, out


def test_a_replaced_supervisor_is_named_not_the_dead_one(proj, monkeypatch):
    e = _entry(proj)
    newer = REG.Entry(**{**e.to_dict(), "supervisor_pid": 9999})
    reads = iter([e, newer, newer])
    monkeypatch.setattr(REG, "supervisor_alive", lambda _e: True)
    monkeypatch.setattr(REG, "read", lambda *_a, **_k: next(reads, newer))
    out = SR.resume(proj, "L1")
    assert out.exit == 3 and "9999" in out.data["refused"][0]["reason"], out
