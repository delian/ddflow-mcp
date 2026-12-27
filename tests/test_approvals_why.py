"""RA-why: `approvals why ID` says who or what approved a request and with which evidence, and
marks policy and window approvals `automatic` so a report never calls them operator-approved."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import open_window
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import approval as AP
from ddflow.services.approvals import audit as AU
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import request as R
from ddflow.services.approvals import why as W
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "complete.force"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def log(repo):
    return EventLog(repo, "bot")


def _state(log):
    return fold(log.read_all(), strict=False)


def _canon(**over):
    base = {"verb": VERB, "agent": "bot", "item": "T1", "target": "", "state": "s1"}
    base.update(over)
    return Canon(**base)


def _file(log, cfg, canon=None):
    return R.file(log, cfg, _state(log), canon or _canon(), reason="r")


def _policy(log, cfg, rule, canon=None, notify=0):
    canon = canon or _canon()
    return E.record_policy(
        log, cfg, subject=canon.subject(), digest=canon.digest(), text="t",
        command=R.command_of(canon, cfg), rule_id=rule, agent="bot", notify=notify,
    )  # fmt: skip


def _why(log, cfg, ask_id):
    return W.explain(_state(log), cfg, ask_id)


def test_an_operator_answer_reports_channel_level_and_proof(log):
    cfg = Config()
    filed = _file(log, cfg)
    E.answer(log, cfg, filed.id, "approved", actor=A.resolve_actor(cfg, "me"), digest=filed.digest)
    w = _why(log, cfg, filed.id)
    assert w["class"] == "operator" and w["automatic"] is False and w["anomaly"] == ""
    assert w["approver"] == "me" and w["channel"] == "cli" and w["level"] == 1
    assert w["evidence"]["digest"] == filed.digest
    assert "attest_id" in w["evidence"] and w["evidence"]["source"] == "terminal"


def test_an_operator_answer_carries_its_attest_proof(log):
    cfg = Config()
    filed = _file(log, cfg)
    E.answer(
        log, cfg, filed.id, "approved", actor=A.resolve_actor(cfg, "me"), digest=filed.digest,
        proof="toolu_abc",
    )  # fmt: skip
    assert _why(log, cfg, filed.id)["evidence"]["attest_id"] == "toolu_abc"


def test_an_old_window_approval_is_not_reported_under_a_later_window(log):
    cfg = Config()
    open_window(log.root)
    first = _policy(log, cfg, "complete_unavailable", _canon(item="T1"))
    later = _policy(log, cfg, "complete_unavailable", _canon(item="T9"))
    st = _state(log)
    rows = asks_of(st)
    opened = next(r for r in rows.values() if r["opened_window"])
    at = clock.epoch(opened["answered_at"], default=0.0)
    w_s = cfg.approvals.standing_window_s
    w = W.explain(st, cfg, first)
    assert w["anomaly"] == "" and w["rule"] == "complete_unavailable"
    assert w["evidence"]["window_start"] == W._iso(at)
    assert w["evidence"]["window_expires"] == W._iso(at + w_s)
    rows[later]["answered_at"] = clock.iso_at(at + w_s / 2)  # inside; the use moves no window
    assert W.explain(st, cfg, later)["evidence"]["window_start"] == W._iso(at)
    rows[later]["answered_at"] = clock.iso_at(at + w_s)  # the first instant outside
    assert W.explain(st, cfg, later)["anomaly"]
    # the operator opens it again: each approval keeps the window it was given in
    again = {**opened, "id": "Qagain", "answered_at": clock.iso_at(at + w_s)}
    rows["Qagain"] = again
    assert W.explain(st, cfg, later)["anomaly"] == ""
    assert W.explain(st, cfg, first)["evidence"]["window_start"] == W._iso(at)


def test_an_automatic_approval_outside_any_opened_window_is_an_anomaly(log):
    w = _why(log, Config(), _policy(log, Config(), "complete_unavailable"))
    assert "operator opened" in w["anomaly"]
    assert w["evidence"]["window_start"] == w["evidence"]["window_expires"] == ""


def test_the_retry_rule_is_its_own_class_and_never_a_window(log):
    cfg = Config()
    ask = _policy(log, cfg, PO.RETRY_RULE_ID, notify=3)
    w = _why(log, cfg, ask)
    assert w["class"] == "retry" and w["automatic"] is True and w["rule"] == PO.RETRY_RULE_ID
    assert "window_start" not in w["evidence"]


def test_another_policy_rule_is_class_policy(log):
    cfg = Config()
    ask = _policy(log, cfg, "baseline_red_auto", notify=1)
    w = _why(log, cfg, ask)
    assert w["class"] == "policy" and w["automatic"] is True


def test_a_pending_request_has_no_approver(log):
    cfg = Config()
    filed = _file(log, cfg)
    w = _why(log, cfg, filed.id)
    assert w["class"] == "none" and w["automatic"] is False and w["anomaly"] == ""


def test_a_denied_request_is_not_an_approval(log):
    cfg = Config()
    filed = _file(log, cfg)
    E.answer(log, cfg, filed.id, "denied", actor=A.resolve_actor(cfg, "me"), digest=filed.digest)
    w = _why(log, cfg, filed.id)
    assert w["class"] == "none" and "denied" in w["summary"]


def test_an_unknown_id_is_none_not_a_guess(log):
    assert W.explain(_state(log), Config(), "nope") is None


# --- hostile input: an approval nobody can explain is flagged, never believed ---


def test_a_hand_written_approved_answer_is_an_anomaly(log):
    cfg = Config()
    filed = _file(log, cfg)
    log.append(
        "ask.answered", filed.id,
        {"id": filed.id, "outcome": "approved", "digest": filed.digest, "by": "me", "human": True},
    )  # fmt: skip
    w = _why(log, cfg, filed.id)
    assert w["class"] == "operator" and w["anomaly"] and w["automatic"] is False


def test_a_forged_policy_flag_on_a_non_policy_answer_is_an_anomaly(log):
    cfg = Config()
    filed = _file(log, cfg)
    log.append(
        "ask.answered", filed.id,
        {"id": filed.id, "outcome": "approved", "digest": filed.digest, "by": "me",
         "via": "cli", "source": "terminal", "human": True, "policy": True},
    )  # fmt: skip
    w = _why(log, cfg, filed.id)
    assert w["anomaly"], w  # a policy answer must be `policy:<rule>` via policy


def test_a_forged_policy_name_without_the_policy_flag_is_an_anomaly(log):
    cfg = Config()
    filed = _file(log, cfg)
    log.append(
        "ask.answered", filed.id,
        {"id": filed.id, "outcome": "approved", "digest": filed.digest,
         "by": "policy:complete_unavailable", "via": "policy", "source": "policy", "human": True},
    )  # fmt: skip
    w = _why(log, cfg, filed.id)
    assert w["anomaly"], w
    assert w["class"] != "window"  # the claim is not believed


def test_a_claimed_high_level_without_proof_is_reported_at_the_verified_level(log):
    cfg = Config()
    filed = _file(log, cfg)
    log.append(
        "ask.answered", filed.id,
        {"id": filed.id, "outcome": "approved", "digest": filed.digest, "by": "me",
         "via": "chat", "source": "terminal", "human": True, "level": 4},
    )  # fmt: skip
    w = _why(log, cfg, filed.id)
    assert w["level"] == 1 and w["claimed_level"] == 4  # the claim is shown, not believed


def test_a_policy_rule_that_is_not_registered_is_an_anomaly(log):
    cfg = Config()
    ask = _policy(log, cfg, "made_up_rule")
    w = _why(log, cfg, ask)
    assert w["anomaly"] and w["automatic"] is True


# --- surfaces ---


def test_audit_rows_carry_the_class_and_mark_automatic(log):
    cfg = Config()
    win = _policy(log, cfg, "complete_unavailable", _canon(item="T1"))
    pol = _policy(log, cfg, "baseline_red_auto", _canon(item="T2"), notify=1)
    ret = _policy(log, cfg, PO.RETRY_RULE_ID, _canon(item="T3"), notify=3)
    op = _file(log, cfg, _canon(item="T4"))
    E.answer(log, cfg, op.id, "approved", actor=A.resolve_actor(cfg, "me"), digest=op.digest)
    rows = {r["id"]: r for r in AU.rows(_state(log), cfg)}
    want = {win: "window", pol: "policy", ret: "retry"}
    for ask, cls in want.items():
        assert rows[ask]["class"] == cls and rows[ask]["automatic"] is True
        line = AU.line(rows[ask])
        assert f"[{cls} automatic]" in line and "operator" not in line
    assert rows[op.id]["class"] == "operator" and rows[op.id]["automatic"] is False
    assert "[operator]" in AU.line(rows[op.id]) and "automatic" not in AU.line(rows[op.id])


def test_the_why_command(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "bot")
    cfg = Config()
    filed = _file(log, cfg)
    open_window(repo)
    ask = _policy(log, cfg, "complete_unavailable", _canon(item="T2"))
    code, out, err = run_cli(repo, "--json", "approvals", "why", ask)
    assert code == 0, err
    body = json.loads(out)
    assert body["why"]["class"] == "window" and body["why"]["automatic"] is True
    assert (
        body["why"]["rule"] == "complete_unavailable"
        and body["why"]["evidence"]["window_expires"] > body["why"]["evidence"]["window_start"]
    )
    code, out, _e = run_cli(repo, "approvals", "why", filed.id)
    assert code == 0 and out.startswith(f"{filed.id}: none")
    assert run_cli(repo, "approvals", "why", "missing")[0] == 1
