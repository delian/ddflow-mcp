"""RA-answered-wake: the lane that asked learns what became of its approval or question.

Temporary repositories and fake lanes (an agent name is a lane); no agent, no network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api import approvals as AP
from ddflow.api import approvals_answer as AA
from ddflow.api import lifecycle as L
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as MARK
from ddflow.services import inbox as IB
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *MARK.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "work", "--globs", "src/t1/*.py")
    return repo


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _file(repo, agent="lane-a", target="critic", state="s1"):
    log = EventLog(repo, agent)
    canon = Canon(verb=VERB, agent=agent, item="T1", target=target, state=state)
    return R.file(log, Config(), _state(repo), canon, reason="needed")


def _inbox(repo, agent="lane-a"):
    return IB.pending(repo, agent)


def _one(repo, agent="lane-a"):
    msgs = _inbox(repo, agent)
    assert len(msgs) == 1, msgs
    assert msgs[0].reason == "approval"
    return msgs[0].text


def _ring(repo, agent="", now=None):
    from ddflow.services.approvals import wake as W

    return W.notify(repo, Config.load(repo), _state(repo), agent=agent, now=now)


def test_an_answered_ask_leaves_an_inbox_message_for_its_requester(proj):
    filed = _file(proj)
    assert not _inbox(proj)
    code, out, err = run_cli(proj, "approvals", "approve", filed.id, "--digest", filed.digest[:12])
    assert code == 0, (out, err)
    text = _one(proj)
    assert filed.id in text and "approved" in text and f"--approval {filed.id}" in text


def test_a_denial_and_then_a_revocation_each_reach_the_requester(proj):
    no = _file(proj)
    assert AA.approvals_deny(proj, no.id, digest=no.digest[:12]).exit == 0
    assert "denied" in _one(proj)
    yes = _file(proj, "lane-b", target="rubber_duck")
    assert AA.approvals_approve(proj, yes.id, digest=yes.digest[:12]).exit == 0
    assert AA.approvals_revoke(proj, yes.id).exit == 0
    texts = [m.text for m in _inbox(proj, "lane-b")]
    assert len(texts) == 2 and "revoked" in texts[1]


def test_a_withdrawal_by_another_reaches_the_requester_but_not_ones_own(proj):
    mine = _file(proj)
    assert AP.approvals_withdraw(proj, mine.id, agent="lane-a").exit == 0
    assert not _inbox(proj)
    theirs = _file(proj, "lane-b", target="rubber_duck")
    E.withdraw(EventLog(proj, "boss"), theirs.id, actor=_person())
    assert [n.outcome for n in _ring(proj)] == ["withdrawn"]
    assert "withdrawn" in _one(proj, "lane-b")


def _person():
    from ddflow.services.approvals import answer as AN

    return AN.person(Config(), "")


def test_a_bulk_approval_tells_the_requester_of_a_superseded_request(proj):
    first = _file(proj, "lane-a")
    log = EventLog(proj, "lane-b")
    canon = Canon(verb=VERB, agent="lane-a", item="T1", target="critic", state="s1")
    second = R.file(log, Config(), _state(proj), canon, reason="needed", dedupe=False)
    assert AA.approvals_approve(proj, first.id, digest=first.digest[:12]).exit == 0
    text = _one(proj, "lane-b")
    assert second.id in text and first.id in text and "superseded" in text


@pytest.mark.parametrize("how", ["live", "spent", "revoked", "stale", "standing_rule"])
def test_a_superseding_approval_is_offered_only_while_it_can_be_used(proj, how):
    from ddflow.services.approvals import consume as CN
    from ddflow.services.approvals import wake as W

    first = _file(proj, "lane-a")
    canon = Canon(verb=VERB, agent="lane-a", item="T1", target="critic", state="s1")
    R.file(EventLog(proj, "lane-b"), Config(), _state(proj), canon, reason="needed", dedupe=False)
    assert AA.approvals_approve(proj, first.id, digest=first.digest[:12]).exit == 0
    now = CLOCK.wall()
    if how == "spent":
        assert CN.spend(EventLog(proj, "lane-a"), canon, first.id, cfg=Config()).ok
    if how == "revoked":
        assert AA.approvals_revoke(proj, first.id).exit == 0
    if how == "stale":
        now += Config().approvals.use_ttl_s + 1
    st = _state(proj)
    if how == "standing_rule":  # a rule's answer belongs to the call that made it
        asks_of(st)[first.id]["policy"] = True
    (note,) = [
        n for n in W.owed(st, Config(), agent="lane-b", now=now) if n.outcome == "superseded"
    ]
    assert first.id in note.text
    assert (f"--approval {first.id}" in note.text) is (how == "live")
    assert ("run the gated command again" in note.text) is (how != "live")
    if how == "live":  # the lane it is offered to can spend it
        mine = Canon(verb=VERB, agent="lane-b", item="T1", target="critic", state="s1")
        assert CN.spend(EventLog(proj, "lane-b"), mine, first.id, cfg=Config()).ok


def test_an_expired_ask_is_told_once_without_any_answer(proj):
    filed = _file(proj)
    later = CLOCK.wall() + Config().agent.ask_ttl_s + 1
    assert [n.outcome for n in _ring(proj, now=later)] == ["expired"]
    assert _ring(proj, now=later) == []
    text = _one(proj)
    assert filed.id in text and "expired" in text


def test_an_expired_ask_reaches_the_requesters_own_wait(proj, monkeypatch):
    filed = _file(proj)
    later = CLOCK.wall() + Config().agent.ask_ttl_s + 1
    monkeypatch.setattr(CLOCK, "wall", lambda: later)
    got = L.wait(proj, item="T1", agent="lane-a", timeout_s=0, poll_s=0.05)
    assert [m["reason"] for m in got.data["wake"]["messages"]] == ["approval"]
    assert filed.id in json.dumps(got.data["wake"])


def test_an_answered_question_sends_one_message_without_the_answer(proj):
    from ddflow.api.approvals_question import approvals_question

    q = approvals_question(proj, "Which port?", item="T1", agent="lane-a").data["id"]
    assert AA.approvals_answer(proj, q, text="sekret-8080").exit == 0
    text = _one(proj)
    assert q in text and "sekret" not in text
    assert _ring(proj) == []


def test_a_spent_approval_needs_no_telling(proj):
    filed = _file(proj)
    log = EventLog(proj, "boss")
    E.answer(log, Config(), filed.id, "approved", actor=_person(), digest=filed.digest)
    log.append("ask.consumed", filed.id, {"id": filed.id, "by": "lane-a"})
    assert _ring(proj) == []


def test_a_standing_rules_answer_sends_nothing(proj):
    E.record_policy(
        EventLog(proj, "lane-a"),
        Config(),
        subject="T1",
        digest="d" * 64,
        text="x",
        command=E.Command(VERB, "a", 1),
        rule_id="r1",
        agent="lane-a",
        consume=False,
    )
    assert _ring(proj) == []


@pytest.mark.parametrize(
    "toml",
    ["[wake]\napproval = false\n", '[wake]\napproval_reasons = ["denied"]\n'],
)
def test_the_wake_can_be_turned_off_or_narrowed(proj, toml):
    path = proj / ".ddflow" / "config.toml"
    path.write_text(path.read_text() + "\n" + toml)
    filed = _file(proj)
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    assert not _inbox(proj)


def test_old_history_is_not_replayed(proj):
    filed = _file(proj)
    E.answer(
        EventLog(proj, "boss"), Config(), filed.id, "denied", actor=_person(), digest=filed.digest
    )
    assert _ring(proj, now=CLOCK.wall() + Config().wake.approval_window_s + 60) == []


def test_a_full_inbox_is_tried_again(proj):
    filed = _file(proj)
    for i in range(Config().lease.inbox_max_pending):
        IB.send(proj, "lane-a", f"noise {i}")
    E.answer(
        EventLog(proj, "boss"), Config(), filed.id, "denied", actor=_person(), digest=filed.digest
    )
    assert _ring(proj) == []
    IB.take(proj, "lane-a")
    assert [n.outcome for n in _ring(proj)] == ["denied"]


def test_a_waiting_loop_tells_every_ask_as_it_runs_out(proj, monkeypatch):
    """Two asks that expire apart: the watch must not stop looking after the first."""
    from ddflow.services.approvals import wake as W

    _file(proj)
    now = [CLOCK.wall()]
    monkeypatch.setattr(CLOCK, "wall", lambda: now[0])
    E.request(
        EventLog(proj, "lane-a"),
        Config(),
        subject="T1",
        digest="e" * 64,
        ttl_s=2 * Config().agent.ask_ttl_s,
    )
    act = W.telling(proj, "lane-a", lambda: (Config(), _state(proj)))
    watch = W.ExpiryWatch(_state(proj), "lane-a", act)
    now[0] += Config().agent.ask_ttl_s + 1
    watch.tick()
    assert len(_inbox(proj)) == 1
    now[0] += Config().agent.ask_ttl_s
    watch.tick()
    assert len(_inbox(proj)) == 2


def test_a_send_that_died_before_its_marker_is_sent_again(proj, monkeypatch):
    from ddflow.services.approvals import wake as W

    filed = _file(proj)
    E.answer(
        EventLog(proj, "boss"), Config(), filed.id, "denied", actor=_person(), digest=filed.digest
    )

    def die(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(IB, "send", die)
        with pytest.raises(KeyboardInterrupt):
            _ring(proj)
    assert [n.outcome for n in _ring(proj)] == ["denied"]
    assert _ring(proj) == [] and (proj / W.MARKERS / f"{filed.id}-denied").exists()


@pytest.mark.parametrize("read_first", [False, True])
def test_a_marker_that_could_not_be_written_does_not_repeat_the_message(
    proj, monkeypatch, read_first
):
    from ddflow.services.approvals import wake as W

    filed = _file(proj)
    E.answer(
        EventLog(proj, "boss"), Config(), filed.id, "denied", actor=_person(), digest=filed.digest
    )

    def full(*_a, **_k):
        raise OSError("no space left")

    with monkeypatch.context() as m:
        m.setattr(W, "mark", full)
        with pytest.raises(OSError):
            _ring(proj)
    if read_first:
        IB.take(proj, "lane-a")
    assert _ring(proj) == [] and len(_inbox(proj)) == (0 if read_first else 1)
    assert (proj / W.MARKERS / f"{filed.id}-denied").exists()


def _deny(proj, filed):
    E.answer(
        EventLog(proj, "boss"), Config(), filed.id, "denied", actor=_person(), digest=filed.digest
    )


def _lose_the_marker(proj, monkeypatch):
    """One notify whose send succeeds and whose marker write fails."""
    from ddflow.services.approvals import wake as W

    def full(*_a, **_k):
        raise OSError("no space left")

    with monkeypatch.context() as m:
        m.setattr(W, "mark", full)
        with pytest.raises(OSError):
            _ring(proj)


def test_an_expired_unread_message_does_not_count_as_delivered(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_INBOX_TTL_S", "60")
    _deny(proj, _file(proj))
    _lose_the_marker(proj, monkeypatch)
    later = CLOCK.wall() + 120
    monkeypatch.setattr(CLOCK, "wall", lambda: later)
    assert [n.outcome for n in _ring(proj)] == ["denied"]


def test_a_tiny_cap_never_swallows_another_asks_notice(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_INBOX_MAX_CHARS", "8")
    _deny(proj, _file(proj))
    _lose_the_marker(proj, monkeypatch)
    second = _file(proj, target="rubber_duck")
    _deny(proj, second)
    assert second.id in [n.ask for n in _ring(proj)]


def test_a_changed_cap_still_finds_the_message_that_was_sent(proj, monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_INBOX_MAX_CHARS", "90")
    _deny(proj, _file(proj))
    _lose_the_marker(proj, monkeypatch)
    monkeypatch.setenv("DDFLOW_LEASE_INBOX_MAX_CHARS", "2000")
    assert _ring(proj) == [] and len(_inbox(proj)) == 1


def test_an_agent_cannot_send_a_message_that_looks_like_a_settled_ask(proj):
    code, _out, err = run_cli(
        proj, "session", "message", "--to", "lane-a", "--text", "approved", "--reason", "approval"
    )
    assert code != 0 and "invalid choice" in err
    assert not _inbox(proj)


def test_the_api_door_refuses_the_internal_reason_too(proj):
    from ddflow.api.knowledge import sessions as S

    out = S.session_message(proj, "lane-a", "approved", reason="approval")
    assert out.exit != 0 and "reason must be one of" in str(out.reason)
    assert not _inbox(proj)


def test_a_heartbeat_says_when_a_notice_could_not_be_delivered(proj):
    assert run_cli(proj, "claim", "T1", "--no-worktree", agent="lane-a")[0] == 0
    filed = _file(proj)
    marks = proj / ".ddflow" / "local" / "asknotify"
    marks.parent.mkdir(parents=True, exist_ok=True)
    marks.write_text("a file where the marker folder belongs")
    assert AA.approvals_approve(proj, filed.id, digest=filed.digest[:12]).exit == 0
    beat = L.heartbeat(proj, "T1", agent="lane-a")
    assert beat.exit == 0
    said = json.dumps(beat.data.get("wake") or {})
    assert "could not record the delivery" in said and "ddflow wait --asks" in said
