"""A headless lane that ended while it waited on the operator is resumed when its ask settles.

Temporary repository, the FAKE agent of test_spawn_resume: no real agent, model or network."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until
from conftest import run_cli
from test_spawn_resume import (
    SESSION_REC,
    _clean_env,  # noqa: F401  (autouse fixture)
    _ended,
    _project,
    _run_to_end,
    _starts,
)
from test_spawn_run import _stop_all, lane_holder

from ddflow.api import approvals_answer as AA
from ddflow.api.approvals_question import approvals_question
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as MARK
from ddflow.services import inbox as IB
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.lanes import registry as REG


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in MARK.HARNESS_MARKERS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo, tmp_path, monkeypatch):
    yield _project(repo, tmp_path, monkeypatch, SESSION_REC)
    _stop_all(repo)


def _file(repo, lane, target="critic"):
    st = fold(EventLog(repo, "probe").read_all(), strict=False)
    canon = Canon(verb="gate.skip.failed_review", agent=lane, item="X-1", target=target, state="s")
    return R.file(EventLog(repo, lane), Config(), st, canon, reason="needed")


def _resumed(repo, tmp_path, lane, starts=2):
    wait_until(lambda: len(_starts(tmp_path)) == starts and _ended(repo, lane), scaled(60))
    assert len(_starts(tmp_path)) == starts
    return _starts(tmp_path)[-1]


@pytest.mark.parametrize("verb", ["approve", "deny"])
def test_an_answer_resumes_the_lane_that_ended_waiting(proj, tmp_path, verb):
    lane = _run_to_end(proj)
    filed = _file(proj, lane)
    act = AA.approvals_approve if verb == "approve" else AA.approvals_deny
    out = act(proj, filed.id, digest=filed.digest[:12])
    assert out.exit == 0 and f"resumed lane {lane}" in out.data["text"], out.data
    second = _resumed(proj, tmp_path, lane)
    assert second["agent"] == lane and filed.id in second["prompt"]
    assert ("approved" if verb == "approve" else "denied") in second["prompt"]
    assert not IB.pending(proj, lane), "the resume carried the message: nothing is left to repeat"


def test_a_lane_that_parked_its_item_and_ended_is_resumed(proj, tmp_path):
    """What ddflow itself tells a headless lane to do when nobody answers: `ddflow pause` with
    the ask on record, then end. The answer comes later and has to re-invoke it."""
    lane = _run_to_end(proj)
    filed = _file(proj, lane)
    code, out, err = run_cli(
        proj, "pause", "X-1", "--note", f"waits for the operator: {filed.id}",
        "--next", f"ddflow wait --approval {filed.id}", agent=lane,
    )  # fmt: skip
    assert code == 0, (out, err)
    for var in ("DDFLOW_AGENT",):
        assert var not in os.environ
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    second = _resumed(proj, tmp_path, lane)
    assert f"{filed.id} (gate.skip.failed_review) is approved: re-run" in second["prompt"]
    assert lane_holder(proj, "X-1") == lane, "the resume takes the parked item again"


def test_an_answered_question_resumes_the_lane_without_the_answer_in_its_prompt(proj, tmp_path):
    lane = _run_to_end(proj)
    q = approvals_question(proj, "Which port?", item="X-1", agent=lane).data["id"]
    assert AA.approvals_answer(proj, q, text="sekret-80").exit == 0
    second = _resumed(proj, tmp_path, lane)
    assert q in second["prompt"] and "sekret" not in second["prompt"]


def test_an_ask_still_open_resumes_nobody(proj, tmp_path):
    lane = _run_to_end(proj)
    first, other = _file(proj, lane), _file(proj, lane, target="rubber_duck")
    assert first.id != other.id
    from ddflow.api import ask_wake

    assert ask_wake.ring(proj) == []
    assert len(_starts(tmp_path)) == 1


def test_a_refused_resume_is_said_and_the_message_stays(proj, tmp_path):
    lane = _run_to_end(proj)
    path = proj / ".ddflow" / "config.toml"
    path.write_text(path.read_text().replace("[spawn]", "[spawn]\nmax_resumes = 0"))
    filed = _file(proj, lane)
    out = AA.approvals_approve(proj, filed.id, digest=filed.digest[:12])
    assert out.exit == 0 and "max_resumes" in out.data["text"]
    assert len(_starts(tmp_path)) == 1
    assert [m.reason for m in IB.pending(proj, lane)] == ["approval"]
    assert "max_resumes" in REG.read(proj, lane).detail


def test_a_full_inbox_still_gets_the_ended_lane_resumed(proj, tmp_path):
    lane = _run_to_end(proj)
    for i in range(Config().lease.inbox_max_pending):
        IB.send(proj, lane, f"noise {i}")
    filed = _file(proj, lane)
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    assert filed.id in _resumed(proj, tmp_path, lane)["prompt"]
    assert len(IB.pending(proj, lane)) == Config().lease.inbox_max_pending, "noise is not taken"


def test_resume_can_be_turned_off(proj, tmp_path):
    lane = _run_to_end(proj)
    path = proj / ".ddflow" / "config.toml"
    path.write_text(path.read_text() + "\n[wake]\nresume_ended = false\n")
    filed = _file(proj, lane)
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    assert len(_starts(tmp_path)) == 1 and IB.pending(proj, lane)


def test_a_lane_somebody_stopped_is_not_resumed(proj, tmp_path, monkeypatch):
    from ddflow.services.lanes import ended as EN

    lane = _run_to_end(proj)
    real = EN.ended_by_lane
    monkeypatch.setattr(
        EN,
        "ended_by_lane",
        lambda events: {
            k: (at, {**data, "class": "operator_stopped"}) for k, (at, data) in real(events).items()
        },
    )
    filed = _file(proj, lane)
    out = AA.approvals_approve(proj, filed.id, digest=filed.digest[:12])
    assert out.exit == 0 and "is not resumed for an answer" in out.data["text"], out.data
    assert REG.read(proj, lane).resumes == 0 and len(_starts(tmp_path)) == 1


#: Run by the fake agent's FIRST start, before it replays: it files an ask and the operator's
#: answer lands while the lane is still running, so nothing that answers can resume it.
ASK_WHILE_RUNNING = """
import os, sys
sys.path[:0] = {path!r}
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.actors import resolve_actor
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E
me = os.environ["DDFLOW_AGENT"]
st = fold(EventLog({repo!r}, "p").read_all(), strict=False)
filed = R.file(EventLog({repo!r}, me), Config(), st,
    Canon(verb="gate.skip.failed_review", agent=me, item="X-1", target="critic", state="s"),
    reason="needed")
os.environ.pop("DDFLOW_AGENT")
for m in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
    os.environ.pop(m, None)
import ddflow.adapters.proc as AP  # this script plays the operator, inside a lane
AP.marked_ancestor = lambda *a, **k: None
E.answer(EventLog({repo!r}, "boss"), Config(), filed.id, "approved",
    actor=resolve_actor(Config(), "operator"), digest=filed.digest)
"""


def test_an_answer_landing_while_the_lane_runs_resumes_it_when_it_ends(proj, tmp_path):
    script = tmp_path / "ask.py"
    script.write_text(ASK_WHILE_RUNNING.format(path=[p for p in sys.path if p], repo=str(proj)))
    agent = tmp_path / "bin" / "claude"
    hook = (
        "import subprocess\n"
        f"if not os.path.exists({str(tmp_path / 'asked')!r}):\n"
        f"    open({str(tmp_path / 'asked')!r}, 'w').close()\n"
        f"    subprocess.run([sys.executable, {str(script)!r}], check=True)\n"
        "os.execv("
    )
    agent.write_text(agent.read_text().replace("os.execv(", hook, 1))
    lane = _run_to_end(proj)
    wait_until(lambda: len(_starts(tmp_path)) == 2 and _ended(proj, lane), scaled(60))
    assert len(_starts(tmp_path)) == 2
    assert "approved" in _starts(tmp_path)[1]["prompt"]


def test_the_control_sessions_watch_resumes_a_lane_whose_ask_ran_out(proj, tmp_path, monkeypatch):
    from ddflow.adapters.clock import DEFAULT as CLOCK
    from ddflow.api import lifecycle as L

    lane = _run_to_end(proj)
    filed = _file(proj, lane)
    later = CLOCK.wall() + Config().agent.ask_ttl_s + 1
    monkeypatch.setattr(CLOCK, "wall", lambda: later)
    L.wait(proj, asks="all", agent="master", timeout_s=0)
    second = _resumed(proj, tmp_path, lane)
    assert filed.id in second["prompt"] and "expired" in second["prompt"]


def test_attesting_the_chat_answer_resumes_the_ended_lane(proj, tmp_path, monkeypatch):
    """The control session's route: the answer is attested, not typed at a terminal."""
    from ddflow.api import approvals_harness as AH
    from ddflow.services.approvals import harness as H

    lane = _run_to_end(proj)
    filed = _file(proj, lane)

    def attested(log, cfg, ask_id, **_kw):
        from ddflow.services.actors import resolve_actor
        from ddflow.services.ask import engine as E

        E.answer(
            EventLog(proj, "boss"), cfg, ask_id, "approved",
            actor=resolve_actor(cfg, "operator"), digest=filed.digest,
        )  # fmt: skip
        return True, f"{ask_id} approved"

    monkeypatch.setattr(H, "attest", attested)
    out = AH.approvals_attest(proj, filed.id)
    assert out.exit == 0 and f"resumed lane {lane}" in out.data["text"], out.data
    assert filed.id in _resumed(proj, tmp_path, lane)["prompt"]


def test_the_watch_reports_an_approval_whose_ended_lane_could_not_be_resumed(proj):
    from ddflow.api import lifecycle as L

    lane = _run_to_end(proj)
    path = proj / ".ddflow" / "config.toml"
    path.write_text(path.read_text().replace("[spawn]", "[spawn]\nmax_resumes = 0"))
    filed = _file(proj, lane)
    first = L.wait(proj, asks="all", agent="master", timeout_s=0)
    assert [a["id"] for a in first.data["asks"]] == [filed.id]
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    again = L.wait(proj, token=first.data["wake"]["token"], agent="master", timeout_s=0)
    assert [(a["id"], a["kind"]) for a in again.data["asks"]] == [(filed.id, "answered")]
