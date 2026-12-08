"""CM-live-owner-claim-guard: a claim under a lane name whose owner is a decidably live OTHER
control session is refused, not silently given epoch+1.

`record_claim` used to take the next epoch for any second session, and `fenced` blocks only a
PREVIOUS owner, so two live controllers sharing one lane name displaced each other without a
word. Now the claim is refused (exit 3) naming the next call; a dead owner's name is still taken
over (epoch+1), the same session never conflicts, and `[lane_owner] fence = off` checks nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services.lanes import owner as OW

LANE = "lane-x"


def _live(session: str, pid: int | None = None) -> PO.Instance:
    pid = pid or os.getpid()
    return PO.Instance(
        session=session,
        boot_id=PO.boot_id(),
        pidns=PO.pid_namespace(),
        host=PO.hostname(),
        pid=pid,
        start=PO.proc_start(pid),
    )


@pytest.fixture
def sleeper():
    procs: list[subprocess.Popen] = []

    def make(session: str) -> PO.Instance:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        procs.append(p)
        return _live(session, p.pid)

    yield make
    for p in procs:
        p.kill()
        p.wait()


def as_session(monkeypatch, who: PO.Instance | None) -> None:
    monkeypatch.setattr(OW, "current_instance", lambda cfg: who)


@pytest.fixture
def proj(repo, monkeypatch) -> Path:
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    assert run_cli(repo, "init")[0] == 0
    for item in ("T1", "T2"):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", f"{item}/*")[0] == 0
    return repo


def _owner(repo: Path) -> OW.Owned:
    return OW.latest(EventLog(repo).read_all())[LANE]


def test_a_second_live_session_is_refused_the_lane_name(proj, monkeypatch, sleeper):
    first, second = _live("s-first"), sleeper("s-second")
    as_session(monkeypatch, first)
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    as_session(monkeypatch, second)
    out = A.claim(proj, "T2", agent=LANE, no_worktree=True)
    assert out.exit == 3, (out.exit, out.reason)
    assert "s-first" in out.reason and "alive" in out.reason
    assert "--agent" in out.reason and "ddflow lanes owners" in out.reason  # the next call
    assert (_owner(proj).epoch, _owner(proj).session) == (1, "s-first")  # no epoch+1


def test_a_dead_owners_name_is_still_taken_over(proj, monkeypatch, sleeper):
    gone = sleeper("s-gone")
    as_session(monkeypatch, gone)
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    os.kill(gone.pid, 9)
    for _ in range(200):  # a bounded wait: SIGKILL is queued, not delivered, when it returns
        if PO.verdict(gone, _live("x"))[0] == "dead":
            break
        time.sleep(0.05)
    assert PO.verdict(gone, _live("x"))[0] == "dead"
    as_session(monkeypatch, _live("s-new"))
    out = A.claim(proj, "T2", agent=LANE, no_worktree=True)
    assert out.exit == 0, out.reason
    assert (_owner(proj).epoch, _owner(proj).session) == (2, "s-new")


def test_the_same_session_never_conflicts(proj, monkeypatch):
    as_session(monkeypatch, _live("s-one"))
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    assert A.claim(proj, "T2", agent=LANE, no_worktree=True).exit == 0
    assert _owner(proj).epoch == 1


def test_fence_off_checks_nothing(proj, monkeypatch, sleeper):
    assert run_cli(proj, "config", "lane_owner.fence", "off", "--local")[0] == 0
    as_session(monkeypatch, _live("s-first"))
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    as_session(monkeypatch, sleeper("s-second"))
    assert A.claim(proj, "T2", agent=LANE, no_worktree=True).exit == 0


def test_an_owner_that_cannot_be_checked_is_not_refused(proj, monkeypatch):
    """Another host: not decidably live, so the claim goes on as before (adopt's own rule)."""
    as_session(monkeypatch, replace(_live("s-far"), host="elsewhere"))
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    as_session(monkeypatch, _live("s-here"))
    assert A.claim(proj, "T2", agent=LANE, no_worktree=True).exit == 0


def test_the_service_answer_is_empty_for_no_owner_and_no_session():
    cfg = Config()
    assert OW.live_other_owner([], cfg, LANE, _live("s")) == ""
    assert OW.live_other_owner([], cfg, LANE, None) == ""


def test_a_claim_that_passed_an_earlier_snapshot_is_refused_under_the_lock(
    proj, monkeypatch, sleeper
):
    """The race: the guard read the log before the first session claimed. The claim asks again
    under the lock, so it is refused there and no lease or epoch+1 is written."""
    first, second = _live("s-first"), sleeper("s-second")
    as_session(monkeypatch, first)
    assert A.claim(proj, "T1", agent=LANE, no_worktree=True).exit == 0
    as_session(monkeypatch, second)
    real, calls = OW.live_other_owner, []

    def stale_first_look(events, cfg, lane, here):
        calls.append(lane)
        return "" if len(calls) == 1 else real(events, cfg, lane, here)

    monkeypatch.setattr(OW, "live_other_owner", stale_first_look)
    out = A.claim(proj, "T2", agent=LANE, no_worktree=True)
    assert len(calls) >= 2, "the lock-time look never happened"
    assert out.exit == 3, (out.exit, out.reason)
    assert (_owner(proj).epoch, _owner(proj).session) == (1, "s-first")
    held = fold(EventLog(proj).read_all(), strict=False).items["T2"].lease
    assert held is None, held
