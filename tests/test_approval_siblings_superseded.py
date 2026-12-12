"""A completed command approval clears only equivalent pending requests."""

from dataclasses import replace

import pytest

from ddflow.api import approvals, approvals_answer, approvals_harness, lifecycle
from ddflow.core import clock, outcome
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors, watch
from ddflow.services.approvals import harness
from ddflow.services.ask import engine


@pytest.mark.parametrize("policy", [False, True], ids=["terminal", "policy"])
def test_approval_supersedes_pending_siblings(repo, cfg, policy):
    log = EventLog(repo, "requester")
    command = engine.Command("fixture.inspect", "prompt", 1)
    subject = "fixture.inspect:sample"
    digest = engine.digest_of("fixture sample")

    def ask(request_log=log, **changes):
        fields = {"subject": subject, "digest": digest, "command": command}
        return engine.request(request_log, cfg, **(fields | changes)).id

    siblings = [ask(), ask(), ask(EventLog(repo, "other-requester"))]
    if policy:
        approved = engine.record_policy(
            log,
            cfg,
            subject=subject,
            digest=digest,
            text="fixture",
            command=command,
            rule_id="fixture",
            agent="requester",
        )
    else:
        approved = ask()
        operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
        engine.answer(log, cfg, approved, engine.APPROVED, actor=operator, digest=digest)

    assert approvals.approvals_pending(repo).data["approvals_pending"] == []
    state = fold(log.read_all(), strict=False)
    winner = engine.get(state, approved)
    assert winner["outcome"] == "approved"
    assert winner["used"] == int(policy)
    answered = next(event for event in log.read_all() if event.kind == "ask.answered")
    assert set(answered.data["supersedes"]) == set(siblings)
    for sibling in siblings:
        row = engine.get(state, sibling)
        assert row["outcome"] == ""
        assert row["used"] == 0
        assert not engine.judge(row, digest).ok
        shown = approvals.approvals_show(repo, sibling).data
        assert shown["approval"]["status"] == "superseded"
        assert shown["approval"]["superseded_by"] == approved
        assert f"superseded by {approved}" in shown["text"]

    # A new request is live even though the identical digest was approved earlier.
    assert ask() in {
        row["id"] for row in approvals.approvals_pending(repo).data["approvals_pending"]
    }


def test_approval_leaves_distinct_requests_pending(repo, cfg):
    log = EventLog(repo, "requester")
    command = engine.Command("fixture.inspect", "prompt", 1)
    subject = "fixture.inspect:sample"
    digest = engine.digest_of("fixture sample")
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))

    def ask(**changes):
        fields = {"subject": subject, "digest": digest, "command": command}
        return engine.request(log, cfg, **(fields | changes)).id

    distinct = {
        ask(subject="fixture.inspect:other"),
        ask(digest=engine.digest_of("distinct sample")),
        ask(command=replace(command, verb="fixture.describe")),
        ask(command=replace(command, min_level=2)),
        ask(command=replace(command, uses=2)),
        ask(with_code=True),
    }
    expired = ask(now=1, ttl_s=2)
    equivalent = ask()
    denied = ask()
    engine.answer(log, cfg, denied, engine.DENIED, actor=operator, digest=digest)
    assert equivalent in {
        row["id"] for row in approvals.approvals_pending(repo).data["approvals_pending"]
    }
    approved = ask()
    engine.answer(log, cfg, approved, engine.APPROVED, actor=operator, digest=digest)

    assert {
        row["id"] for row in approvals.approvals_pending(repo).data["approvals_pending"]
    } == distinct
    assert approvals.approvals_show(repo, expired).data["approval"]["status"] == "expired"
    assert approvals.approvals_show(repo, denied).data["approval"]["status"] == "denied"


def test_approval_keeps_siblings_when_the_answer_lacks_the_required_assurance(repo, cfg):
    log = EventLog(repo, "requester")
    command = engine.Command("fixture.inspect", "prompt", 2)
    subject = "fixture.inspect:sample"
    digest = engine.digest_of("fixture sample")
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
    sibling = engine.request(log, cfg, subject=subject, digest=digest, command=command).id
    approved = engine.request(log, cfg, subject=subject, digest=digest, command=command).id
    engine.answer(log, cfg, approved, engine.APPROVED, actor=operator, digest=digest, level=1)

    assert [row["id"] for row in approvals.approvals_pending(repo).data["approvals_pending"]] == [
        sibling
    ]


def _two_requests(repo, cfg, *, winner_with_code=False):
    log = EventLog(repo, "requester")
    command = engine.Command("fixture.inspect", "prompt", 1)
    digest = engine.digest_of("fixture sample")
    subject = "fixture.inspect:sample"
    first = engine.request(log, cfg, subject=subject, digest=digest, command=command)
    second = engine.request(
        log, cfg, subject=subject, digest=digest, command=command, with_code=winner_with_code
    )
    return log, digest, first.id, second.id


def test_replay_keeps_a_sibling_expired_at_the_recorded_answer_time(repo, cfg):
    log, digest, sibling, winner = _two_requests(repo, cfg)
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
    engine.answer(log, cfg, winner, engine.APPROVED, actor=operator, digest=digest)
    events = log.read_all()
    answer = next(event for event in events if event.kind == "ask.answered")
    at = clock.epoch(answer.ts, default=0.0)
    assert sibling in answer.data["supersedes"]

    # Replay the same series with the sibling's expiry just before the answer.
    replay = [
        replace(event, data={**event.data, "expires_at": clock.iso_at(at - 1)})
        if event.kind == "ask.requested" and event.subject == sibling
        else event
        for event in events
    ]
    row = engine.get(fold(replay, strict=False), sibling)
    assert engine.status(row, at) == engine.EXPIRED
    assert "superseded_by" not in row


def test_code_required_approval_can_supersede_a_request_without_a_code(repo, cfg):
    log, digest, sibling, winner = _two_requests(repo, cfg, winner_with_code=True)
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
    engine.answer(log, cfg, winner, engine.APPROVED, actor=operator, digest=digest)

    shown = approvals.approvals_show(repo, sibling).data["approval"]
    assert shown["status"] == "superseded"
    assert shown["superseded_by"] == winner


@pytest.mark.parametrize("all_pending", [False, True], ids=["explicit", "all"])
def test_bulk_approval_reports_a_sibling_it_superseded(repo, cfg, monkeypatch, all_pending):
    _, _, winner, sibling = _two_requests(repo, cfg)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    ids = [] if all_pending else [winner, sibling]
    result = approvals_answer.approvals_approve_bulk(repo, ids, all_pending=all_pending)

    assert result.exit == outcome.OK, result.reason
    assert result.data["id"] == [winner]
    assert f"{sibling} superseded by {winner}" in result.data["text"]


def test_bulk_approval_keeps_a_superseded_siblings_digest_refusal(repo, cfg, monkeypatch):
    _, digest, winner, sibling = _two_requests(repo, cfg)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    result = approvals_answer.approvals_approve_bulk(
        repo, [f"{winner}:{digest}", f"{sibling}:{engine.digest_of('different fixture')}"]
    )

    assert result.exit == outcome.REFUSED
    assert result.data["id"] == [winner]
    assert result.data["refused"][0]["id"] == sibling
    assert "say which one you read" in result.data["refused"][0]["reason"]


def test_attest_all_reports_a_sibling_it_superseded(repo, cfg, monkeypatch):
    _, _, winner, sibling = _two_requests(repo, cfg)

    def transcript_answer(_cfg, row, *, typed_only):
        return harness.Attested("fixture-answer", harness.labels(row["id"])[0], "", "fixture.jsonl")

    monkeypatch.setattr(harness, "find", transcript_answer)
    result = approvals_harness.approvals_attest_all(repo)

    assert result.exit == outcome.OK, result.reason
    assert result.data["id"] == [winner]
    assert f"{sibling} superseded by {winner}" in result.data["text"]


def test_wait_on_a_superseded_approval_names_the_winner(repo, cfg):
    log, digest, sibling, winner = _two_requests(repo, cfg)
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
    engine.answer(log, cfg, winner, engine.APPROVED, actor=operator, digest=digest)

    result = lifecycle.wait(repo, approval=sibling, timeout_s=0)

    assert result.exit == outcome.OK, result.reason
    assert result.data["approval"] == sibling
    assert result.data["ready"] == [winner]
    assert f"--approval {winner}" in result.data["advice"]


@pytest.mark.parametrize("consume", [False, True], ids=["deferred", "spent"])
def test_wait_on_a_superseded_approval_reports_a_policy_answer(repo, cfg, consume):
    log, digest, sibling, _ = _two_requests(repo, cfg)
    winner = engine.record_policy(
        log,
        cfg,
        subject="fixture.inspect:sample",
        digest=digest,
        text="fixture",
        command=engine.Command("fixture.inspect", "prompt", 1),
        rule_id="fixture",
        agent="requester",
        consume=consume,
    )

    for ask in (sibling, winner):
        result = lifecycle.wait(repo, approval=ask, timeout_s=0)
        assert result.exit == outcome.NOTHING
        assert not result.data["waitable"]
        assert winner in result.reason
        assert ("is spent" if consume else "was approved by policy") in result.reason


def test_a_watch_drops_the_mark_of_a_superseded_request(repo, cfg):
    log, digest, sibling, winner = _two_requests(repo, cfg)
    first = lifecycle.wait(repo, asks="all", agent="lead", timeout_s=0)
    assert set(first.data["ready"]) == {sibling, winner}
    operator = actors.Actor("operator", "operator", "terminal", frozenset({"approve"}))
    engine.answer(log, cfg, winner, engine.APPROVED, actor=operator, digest=digest)

    token = first.data["wake"]["token"]
    later = lifecycle.wait(repo, token=token, agent="lead", timeout_s=0)

    marks = watch.decode_wait(later.data["wake"]["token"])["seen"]
    assert [m for m in marks if m.startswith(f"{sibling}:")] == []
    assert [m for m in marks if m.startswith(f"{winner}:")], "an unspent answer is still owed"
