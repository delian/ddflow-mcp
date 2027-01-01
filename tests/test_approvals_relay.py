"""AP-relay-batch: `ddflow approvals relay` prints one bounded AskUserQuestion payload, attests the
answered, and withdraws what became moot. It never approves anything itself."""

from __future__ import annotations

import time

from conftest import run_cli

from ddflow.api import approvals_relay as AR
from ddflow.core import outcome
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import harness
from ddflow.services.ask import engine as E

CMD = E.Command("fixture.inspect", "prompt", 1)


def _ask(log, cfg, name="s", digest="d", **kw):
    fields = {"subject": f"fixture.inspect:{name}", "digest": E.digest_of(digest), "command": CMD}
    fields.update(kw)
    return E.request(log, cfg, text=f"approve {name} {digest}", **fields).id


def _row(log, ask_id):
    return asks_of(fold(log.read_all(), strict=False))[ask_id]


def _policy(log, cfg, name="s", digest="d", consume=False):
    return E.record_policy(
        log,
        cfg,
        subject=f"fixture.inspect:{name}",
        digest=E.digest_of(digest),
        text="fixture",
        command=CMD,
        rule_id="fixture",
        agent="bot",
        consume=consume,
    )


def test_three_pending_one_superseded_one_duplicate_yield_one_question(repo, cfg):
    log = EventLog(repo, "bot")
    policy = _policy(log, cfg, "a", "x")
    superseded = _ask(log, cfg, "a", "x")  # the identical command is already approved
    older = _ask(log, cfg, "b", "y")
    newer = _ask(log, cfg, "b", "y")  # identical, newer
    out = AR.approvals_relay(repo, agent="bot")
    assert out.exit == outcome.OK, out.reason
    assert out.data["ids"] == [newer]
    assert len(out.data["input"]["questions"]) == 1
    by = {w["id"]: w for w in out.data["withdrawn"]}
    assert set(by) == {superseded, older}
    assert policy in by[superseded]["reason"] and newer in by[older]["reason"]
    assert _row(log, superseded)["state"] == "superseded"
    assert _row(log, superseded)["superseded_by"] == policy
    assert _row(log, older)["state"] == "withdrawn"
    assert _row(log, newer)["state"] == "pending"  # relayed, never answered
    assert _row(log, policy)["outcome"] == "approved"


def test_question_text_is_the_canonical_text_unchanged(repo, cfg):
    log = EventLog(repo, "bot")
    one = _ask(log, cfg, "only", "z")
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["input"]["questions"][0]["question"] == _row(log, one)["text"]
    assert "AskUserQuestion" in out.data["text"]


def test_a_dialog_holds_four_questions_the_oldest_first(repo, cfg):
    mine, other = EventLog(repo, "zed"), EventLog(repo, "ann")
    for i in range(3):
        _ask(mine, cfg, f"m{i}", f"m{i}")
    for i in range(3):
        _ask(other, cfg, f"o{i}", f"o{i}")
    out = AR.approvals_relay(repo, agent="bot")
    assert len(out.data["ids"]) == 4 and out.data["more"] == 2
    assert [g["agent"] for g in out.data["groups"]] == ["zed"] * 3 + ["ann"]
    assert AR.approvals_relay(repo, limit=5, agent="bot").exit == outcome.REFUSED
    assert len(AR.approvals_relay(repo, limit=1, agent="bot").data["ids"]) == 1


def test_attest_records_each_answered_request_and_prints_the_rest(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    first, second = _ask(log, cfg, "a", "a"), _ask(log, cfg, "b", "b")
    third = _ask(log, cfg, "c", "c")
    answered = {first, second}

    def attest(lg, c, ask_id, **_k):
        if ask_id in answered:
            return True, f"{ask_id} attested"
        return False, harness.WAITING + "no answer"

    monkeypatch.setattr(harness, "attest", attest)
    monkeypatch.setattr(
        harness,
        "attest_pending",
        lambda lg, c, **k: [
            {"id": r["id"], **dict(zip(("ok", "message"), attest(lg, c, r["id"]), strict=True))}
            for r in E.pending(fold(lg.read_all(), strict=False))
        ],
    )
    out = AR.approvals_relay(repo, attest=True, agent="bot")
    assert out.exit == outcome.OK, out.reason
    assert set(out.data["attested"]) == {first, second}
    assert f"{first} attested" in out.data["text"]
    assert third in out.data["ids"]


def test_a_withdrawn_request_cannot_be_attested(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    _ask(log, cfg, "b", "y")
    older = _ask(log, cfg, "b", "y")
    newest = _ask(log, cfg, "b", "y")
    AR.approvals_relay(repo, agent="bot")
    ok, message = harness.attest(log, cfg, older)
    assert not ok and "withdrawn" in message
    assert _row(log, newest)["state"] == "pending"


def test_a_stale_request_expires_with_the_reason(repo, cfg):
    log = EventLog(repo, "bot")
    run_cli(repo, "init")
    conf = repo / ".ddflow" / "config.toml"
    conf.write_text(conf.read_text() + "\n[approvals]\nstale_after_s = 1\n")
    old = E.request(
        log,
        cfg,
        subject="fixture.inspect:old",
        digest=E.digest_of("o"),
        text="old q",
        command=CMD,
    ).id
    time.sleep(1.5)
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["withdrawn"][0]["id"] == old and "stale" in out.data["withdrawn"][0]["reason"]
    assert _row(log, old)["state"] == "expired"
    assert out.data["ids"] == []


def test_a_spent_approval_does_not_cover_a_later_request(repo, cfg):
    log = EventLog(repo, "bot")
    _policy(log, cfg, "a", "x", consume=True)  # answered and spent before the request exists
    kept = _ask(log, cfg, "a", "x")
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["withdrawn"] == [] and out.data["ids"] == [kept]


def test_relay_over_the_cli(repo, cfg):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "relay", agent="bot")
    assert code == 2, (out, err)  # nothing waits: not a success


def test_an_insufficient_assurance_winner_does_not_withdraw_a_stronger_sibling(repo, cfg):
    log = EventLog(repo, "bot")
    strong = E.Command("fixture.inspect", "prompt", 2)
    sibling = _ask(log, cfg, "a", "x", command=strong)
    E.record_policy(
        log, cfg, subject="fixture.inspect:a", digest=E.digest_of("x"), text="f",
        command=strong, rule_id="fixture", agent="bot", consume=False,
    )  # fmt: skip
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["withdrawn"] == [] and sibling in out.data["ids"]
    assert _row(log, sibling)["state"] == "pending"


def test_a_typed_only_request_is_not_offered_as_a_tool_question(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    t3 = _ask(log, cfg, "t", "t", command=E.Command("fixture.inspect", "prompt", 3))
    monkeypatch.setattr(harness, "chat_t3", lambda _cfg: True)
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["ids"] == [] and out.data["typed"][0]["id"] == t3
    assert f"approve {t3}" in out.data["text"]


def test_a_refused_attestation_keeps_the_relay_refused(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    _ask(log, cfg, "a", "a")
    refusal = outcome.refused(
        "approvals.attest",
        "1 attested; 1 refused",
        id=["Qa"],
        refused=[{"id": "Qb", "reason": "no"}],
    )
    monkeypatch.setattr(AR.AH, "approvals_attest_all", lambda *a, **k: refusal)
    out = AR.approvals_relay(repo, attest=True, agent="bot")
    assert out.exit == outcome.REFUSED and "Qb: no" in out.reason
    assert out.data["attested"] == ["Qa"] and out.data["ids"]  # the next batch is still returned


def test_a_t3_request_without_the_opt_in_is_reported_not_hidden(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    t3 = _ask(log, cfg, "t", "t", command=E.Command("fixture.inspect", "prompt", 3))
    monkeypatch.setattr(harness, "chat_t3", lambda _cfg: False)
    out = AR.approvals_relay(repo, agent="bot")
    assert out.exit == outcome.OK and out.data["ids"] == []
    assert out.data["skipped"][0]["id"] == t3 and t3 in out.data["text"]


def test_an_assurance_exception_counts_as_covering(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    strong = E.Command("fixture.inspect", "prompt", 2)
    sibling = _ask(log, cfg, "a", "x", command=strong)
    E.record_policy(
        log, cfg, subject="fixture.inspect:a", digest=E.digest_of("x"), text="f",
        command=strong, rule_id="fixture", agent="bot", consume=False,
    )  # fmt: skip
    monkeypatch.setitem(E.ASSURANCE_EXCEPTIONS, "policy", lambda *_a: True)
    out = AR.approvals_relay(repo, agent="bot")
    assert [w["id"] for w in out.data["withdrawn"]] == [sibling]


def test_a_request_answered_meanwhile_is_not_withdrawn(repo, cfg, monkeypatch):
    from ddflow.services.approvals import relay as RL

    log = EventLog(repo, "bot")
    _ask(log, cfg, "b", "y")
    newer = _ask(log, cfg, "b", "y")
    seen = {}
    real = RL._reason

    def racing(row, rows, c, now, live):  # a person closes the older request after the first check
        got = real(row, rows, c, now, live)
        if not seen:
            seen["x"] = 1
            log.append("ask.withdrawn", row["id"], {"id": row["id"], "by": "person"})
        return got

    monkeypatch.setattr(RL, "_reason", racing)
    assert RL.tidy(log, cfg, by="bot") == []
    assert _row(log, newer)["state"] == "pending"


def test_a_mixed_batch_still_names_the_t3_request_in_the_text(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    plain = _ask(log, cfg, "a", "a")
    t3 = _ask(log, cfg, "t", "t", command=E.Command("fixture.inspect", "prompt", 3))
    monkeypatch.setattr(harness, "chat_t3", lambda _cfg: False)
    out = AR.approvals_relay(repo, agent="bot")
    assert out.data["ids"] == [plain]
    assert t3 in out.data["text"] and "AskUserQuestion" in out.data["text"]


def test_an_unsupported_t3_beside_an_l2_request_does_not_hide_the_batch(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    plain = _ask(log, cfg, "a", "a")
    t3 = _ask(log, cfg, "t", "t", command=E.Command("fixture.inspect", "prompt", 3))
    monkeypatch.setattr(harness, "chat_t3", lambda _cfg: False)
    out = AR.approvals_relay(repo, attest=True, agent="bot")
    assert out.exit == outcome.OK and out.data["ids"] == [plain] and out.data["refused"] == []
    assert t3 in out.data["text"] and plain in out.data["text"]
    _code, so, se = run_cli(repo, "approvals", "relay", "--attest", agent="bot")
    assert plain in so + se


def test_a_refusal_reason_carries_the_batch_for_the_plain_cli(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    plain = _ask(log, cfg, "a", "a")
    refusal = outcome.refused(
        "approvals.attest", "x", id=[], refused=[{"id": "Qb", "reason": "no"}]
    )
    monkeypatch.setattr(AR.AH, "approvals_attest_all", lambda *a, **k: refusal)
    out = AR.approvals_relay(repo, attest=True, agent="bot")
    assert out.exit == outcome.REFUSED and plain in out.reason


def test_a_superseded_waiter_is_pointed_at_the_winner(repo, cfg):
    from ddflow.api import lifecycle

    log = EventLog(repo, "bot")
    policy = _policy(log, cfg, "a", "x")
    sibling = _ask(log, cfg, "a", "x")
    AR.approvals_relay(repo, agent="bot")
    got = lifecycle.wait(repo, approval=sibling, timeout_s=0)
    text = str(got.data) + got.reason
    assert policy in text and "withdrawn" not in text


def test_a_user_run_sessions_request_is_named_not_hidden(repo, cfg, monkeypatch):
    log = EventLog(repo, "bot")
    mine = _ask(log, cfg, "a", "a")
    monkeypatch.setattr(AR.CA, "users_own", lambda *_a, **_k: {"bot": "C-1"})
    out = AR.approvals_relay(repo, agent="bot")
    assert out.exit == outcome.OK and out.data["ids"] == []
    assert mine in out.data["text"] and "C-1" in out.data["text"]
