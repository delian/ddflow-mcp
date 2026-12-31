"""A person's denial of an act ends the matter for that verb, item and target until the person says
otherwise: no standing rule, no retry count, no away window and no automatic acceptance answers it
(B-retry-rule-approves-after-operator-denied)."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import (  # noqa: F401
    _a_person_fixture,
    _cfg,
    _person_only_record,
    _proj_fixture,
    _state,
    open_window,
)
from away_support import away_cfg, claim_canon, item_with_a_vanished_holder, opened

from ddflow.core import clock
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import gate_accept as GA
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import sites
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

PERSON = A.Actor("t", "operator", "credential", frozenset({"approve"}))


def _canon(verb="complete.force", target="unit_tests", item="T1", state="s") -> Canon:
    return Canon(verb=verb, agent="bot", item=item, target=target, state=state)


def _says(repo, cfg, canon: Canon, outcome: str) -> str:
    """The person answers a request of ``canon``."""
    log = EventLog(repo, "bot")
    ask = C.operator_gate(log, cfg, canon, approval_id="request").ask_id
    row = asks_of(_state(repo))[ask]
    E.answer(log, cfg, ask, outcome, actor=PERSON, digest=row["digest"])
    return ask


def _answers_of_rules(repo) -> list[str]:
    return [r["answered_by"] for r in asks_of(_state(repo)).values() if r["policy"]]


def test_the_retry_rule_never_answers_an_act_the_person_denied(proj):
    cfg = _cfg(policy=[], auto_approve_after_retries=2)
    log = EventLog(proj, "bot")
    for _ in range(2):
        last = C.operator_gate(log, cfg, _canon()).ask_id
    E.answer(log, cfg, last, "denied", actor=PERSON, digest=asks_of(_state(proj))[last]["digest"])
    for state in ("s", "s", "another tree", "another tree"):  # a new digest is the same act
        got = C.operator_gate(log, cfg, _canon(state=state))
        assert not got.ok, got.message
        assert last in got.message  # the agent is told the person said no, and which request
    assert _answers_of_rules(proj) == []


def test_the_person_saying_otherwise_reopens_it(proj):
    cfg = _cfg(policy=[], auto_approve_after_retries=2)
    _says(proj, cfg, _canon(), "denied")
    _says(proj, cfg, _canon(), "approved")
    log = EventLog(proj, "bot")
    fired = [C.operator_gate(log, cfg, _canon(state="later")).ok for _ in range(4)]
    assert any(fired)


@pytest.mark.parametrize(
    "denied,asked,held",
    [
        ("unit_tests", "ci,unit_tests", True),  # forcing past it among others is forcing past it
        ("ci,unit_tests", "ci", True),
        ("unit_tests", "ci", False),
    ],
)
def test_a_denied_gate_stays_denied_inside_a_list_of_gates(proj, denied, asked, held):
    cfg = _cfg()
    _says(proj, cfg, _canon(target=denied), "denied")
    assert bool(E.denial(_state(proj), _canon(target=asked).subject())) is held


@pytest.mark.parametrize("other", [{"item": "T2"}, {"verb": "approve.partial"}])
def test_a_denial_is_of_that_act_and_item_alone(proj, other):
    _says(proj, _cfg(), _canon(), "denied")
    assert E.denial(_state(proj), _canon(**other).subject()) is None


@pytest.mark.parametrize("rule_id", sorted(PO.RULES))
def test_no_standing_rule_answers_a_denied_act(proj, monkeypatch, rule_id):
    """Each rule, its own condition taken as met: what stops it is the denial alone."""
    rule = PO.RULES[rule_id]
    met = replace(rule, when=lambda it, target, cfg: True, verify=None, verify_facts=None)
    monkeypatch.setitem(PO.RULES, rule_id, met)
    EventLog(proj, "bot").append(
        "lease.acquired",
        "T1",
        {"holder": "bot", "at": clock.now_utc().timestamp(), "ttl_s": 3600, "globs": ["t.py"]},
    )
    cfg = _cfg(policy=[rule_id], policy_max_uses=99, standing_verbs=[rule.verb])
    open_window(proj, cfg)
    canon = _canon(verb=rule.verb)
    if canon.site.min_level > 1 or canon.site.tier == sites.T3:
        pytest.skip(f"{rule_id}: no rule may answer {rule.verb} at all")
    log = EventLog(proj, "bot")
    assert C.operator_gate(log, cfg, _canon(verb=rule.verb, state="before")).ok, rule_id
    _says(proj, cfg, canon, "denied")
    before = _answers_of_rules(proj)
    assert not C.operator_gate(log, cfg, canon).ok
    assert _answers_of_rules(proj) == before
    with pytest.raises(E.AskRefused, match="denied"):  # the writer of every rule answer refuses too
        PO.record_auto(log, cfg, canon, "t", rule_id)
    _says(proj, cfg, canon, "approved")
    assert C.operator_gate(log, cfg, _canon(verb=rule.verb, state="after")).ok, rule_id


def test_an_away_window_does_not_answer_a_denied_act(repo, monkeypatch):
    now = [datetime(2026, 12, 30, 20, 0, tzinfo=UTC)]
    monkeypatch.setattr(clock, "now_utc", lambda: now[0])
    proj = item_with_a_vanished_holder(repo)
    cfg = away_cfg(max_hours=30, max_uses=9)
    opened(proj, cfg, now, hours=8)
    log = EventLog(proj, "bot")
    assert C.operator_gate(log, cfg, claim_canon(), reason="r").ok
    _says(proj, cfg, replace(claim_canon(), state="x"), "denied")
    now[0] += timedelta(minutes=5)
    assert not C.operator_gate(log, cfg, replace(claim_canon(), state="y"), reason="r").ok


def test_an_automatic_baseline_acceptance_does_not_stand_over_a_denial(proj):
    cfg = _cfg()
    it = _person_only_record()({"accepted": True, "ids": ["tests/t.py::test_x"]})
    st = _state(proj)
    assert GA.accepted(st, it, "unit_tests", cfg).ok
    assert not GA.denied(st, "T1", "unit_tests")
    _says(proj, cfg, _canon(), "approved")  # another verb: nothing changes
    _deny_partial(proj, cfg)
    st = _state(proj)
    got = GA.accepted(st, it, "unit_tests", cfg)
    assert not got.ok and "denied" in got.reason
    assert GA.denied(st, "T1", "unit_tests")


def _deny_partial(repo, cfg) -> None:
    log = EventLog(repo, "bot")
    canon = _canon(verb="approve.partial")
    ask = E.request(
        log,
        cfg,
        subject=canon.subject(),
        digest=canon.digest(),
        text="accept?",
        command=PO.R.command_of(canon, cfg, agent_reason=""),
    )
    E.answer(log, cfg, ask.id, "denied", actor=PERSON, digest=canon.digest())


def test_an_older_unspent_approval_does_not_survive_a_later_denial(proj):
    cfg = _cfg()
    log = EventLog(proj, "bot")
    older = _says(proj, cfg, _canon(), "approved")
    _says(proj, cfg, _canon(state="later"), "denied")
    got = C.spend(log, _canon(), older, cfg=cfg)
    assert not got.ok and "denied" in got.message


def test_a_spend_recorded_after_its_effect_is_never_refused(proj):
    """The pins rule records its use once the recipe has re-recorded (`consume=False`): by then it
    happened, and the log must say so, whatever the person says afterwards."""
    cfg = _cfg()
    log = EventLog(proj, "bot")
    canon = _canon()
    stamp = PO._approved(log, cfg, canon, "r", "complete_unavailable", consume=False)
    _says(proj, cfg, canon, "denied")
    PO.consume_policy(log, stamp["ask"], agent="bot", verb=canon.verb, digest=stamp["digest"])
    assert asks_of(_state(proj))[stamp["ask"]]["used"] == 1


def test_a_persons_older_grant_of_a_partial_does_not_outlive_their_later_no(proj):
    cfg = _cfg()
    it = _person_only_record()({"accepted": False})
    log = EventLog(proj, "bot")

    def grant():
        log.append(
            "approval.granted",
            GA.subject("T1", "unit_tests"),
            {"digest": GA.digest(it, "unit_tests"), "human": True, "user": "op"},
        )

    grant()
    assert GA.accepted(_state(proj), it, "unit_tests", cfg).ok
    _deny_partial(proj, cfg)
    got = GA.accepted(_state(proj), it, "unit_tests", cfg)
    assert not got.ok and "denied" in got.reason
    grant()  # the person says otherwise, by their own command
    assert GA.accepted(_state(proj), it, "unit_tests", cfg).ok
