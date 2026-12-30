"""AWY-window, the hostile half: an agent that writes the event log by hand, rewords the question or
reuses an answer opens no away window, and what it wrote is named by doctor."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import WINDOW_PROOF, _a_person_fixture  # noqa: F401
from away_support import (
    answer_open,
    away_cfg,
    claim_canon,
    item_with_a_vanished_holder,
    opened,
    state_of,
)
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import clock
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.approvals import audit as AU
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import question as Q
from ddflow.services.ask import engine as E
from ddflow.services.away import plan as PL
from ddflow.services.away import window as AW

T0 = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)


@pytest.fixture
def at(monkeypatch):
    now = [T0]
    monkeypatch.setattr(clock, "now_utc", lambda: now[0])
    return now


@pytest.fixture
def proj(repo):
    return item_with_a_vanished_holder(repo)


def _fires(repo, cfg) -> bool:
    return C.operator_gate(EventLog(repo, "bot"), cfg, claim_canon(), reason="r").ok


def _claims_open(repo, ask_id: str) -> None:
    EventLog(repo, "bot").append(
        "away.opened",
        ask_id,
        {
            "ask": ask_id, "by": "harness:me", "via": "harness", "level": 2, "profile": "standard",
            "start": "2026-12-30T00:00:00Z", "end": "2027-12-30T00:00:00Z",
            "rules": ["claim_unavailable=99"],
        },
    )  # fmt: skip


def _ignored(repo, cfg, at, because: str = "") -> None:
    """The claim arms nothing, and doctor says so."""
    assert not _fires(repo, cfg)
    assert AW.current(state_of(repo), cfg) is None
    said = [
        f for f in AU.findings(state_of(repo), cfg, now=at[0].timestamp()) if "away window" in f
    ]
    assert len(said) == 1 and "ignored" in said[0] and because in said[0], said


def _plan(cfg, at, **over):
    return {**PL.build(cfg, now=at[0].timestamp(), hours=8), **over}


def _asked(repo, cfg, at, plan, *, text="", options=(AW.OPEN_IT, AW.KEEP_SHUT)) -> str:
    """A question filed past `AW.ask`, as an agent with the library in hand would."""
    return Q.file(
        EventLog(repo, "bot"), cfg, agent="bot", text=text or AW.question_text(plan),
        options=list(options), key="away:" + json.dumps(plan, sort_keys=True, separators=(",", ":")),
        now=at[0].timestamp(),
    ).id  # fmt: skip


def test_a_record_with_no_question_behind_it(proj, at):
    cfg = away_cfg()
    _claims_open(proj, "Qnone")
    _ignored(proj, cfg, at, "no question")


def test_a_question_nobody_answered(proj, at):
    cfg = away_cfg()
    _claims_open(proj, _asked(proj, cfg, at, _plan(cfg, at)))
    _ignored(proj, cfg, at, "not answered")


def test_another_question_the_operator_did_answer(proj, at):
    cfg = away_cfg()
    log = EventLog(proj, "bot")
    ask = Q.file(log, cfg, agent="bot", text="Tea?", options=["yes", "no"], now=at[0].timestamp())
    answer_open(proj, cfg, ask.id, choice="yes")
    _claims_open(proj, ask.id)
    _ignored(proj, cfg, at, "no question about an away window")


def test_harmless_words_over_a_real_plan(proj, at):
    """The person agreed to what they read, not to what the question carried."""
    cfg = away_cfg()
    ask_id = _asked(proj, cfg, at, _plan(cfg, at), text="Shall I tidy the docs tonight?")
    answer_open(proj, cfg, ask_id)
    _claims_open(proj, ask_id)
    _ignored(proj, cfg, at, "did not ask the operator")
    with pytest.raises(AW.NotOpened):
        AW.open_with(EventLog(proj, "bot"), cfg, ask_id)


def test_a_question_whose_words_and_record_differ(proj, at):
    """`text` is what the chat shows, `canon` what is checked: both must be ddflow's."""
    cfg = away_cfg()
    log, plan = EventLog(proj, "bot"), _plan(cfg, at)
    canon = json.dumps(
        {
            "item": "", "key": "away:" + json.dumps(plan, sort_keys=True, separators=(",", ":")),
            "options": [AW.OPEN_IT, AW.KEEP_SHUT], "text": AW.question_text(plan),
        },
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )  # fmt: skip
    got = E.request(
        log, cfg, subject="x", kind=E.QUESTION, text="Agent bot asks: Shall I tidy the docs?",
        digest=E.digest_of(canon), canon=canon, options=[AW.OPEN_IT, AW.KEEP_SHUT],
        now=at[0].timestamp(),
    )  # fmt: skip
    answer_open(proj, cfg, got.id)
    _claims_open(proj, got.id)
    _ignored(proj, cfg, at, "did not ask the operator")


def test_a_choice_that_does_not_say_what_it_does(proj, at):
    cfg = away_cfg()
    ask_id = _asked(proj, cfg, at, _plan(cfg, at), options=(AW.OPEN_IT, "Ask me later"))
    answer_open(proj, cfg, ask_id)
    _claims_open(proj, ask_id)
    _ignored(proj, cfg, at, "did not ask the operator")


@pytest.mark.parametrize(
    "over",
    [
        {"rules": {"skip_after_unavailable": 1}},
        {"rules": {"skip_exhausted_rounds_triaged": 1}},
        {"rules": {"auto-after-retries": 1}},
        {"rules": {"claim_unavailable": 0}},
        {"rules": {"claim_unavailable": True}},
        {"rules": {}},
        {"end": "2027-01-30T00:00:00Z"},
        {"end": "2026-12-30T00:00:00Z"},
        {"end": "tomorrow"},
        {"v": 2},
        {"extra": "field"},
        {"zone": "Mars/Olympus"},
        {"repeat": {"days": ["mon"], "from": "22:00", "until": "07:00", "last": "2099-01-01"}},
        {"repeat": {"days": [], "from": "22:00", "until": "07:00", "last": "2027-01-10"}},
        {"repeat": {"days": ["mon"], "from": "x", "until": "07:00", "last": "2027-01-10"}},
        {"repeat": "daily"},
    ],
)
def test_a_plan_ddflow_would_never_build_is_ignored_even_when_agreed_to(proj, at, over):
    """Skips, the retry rule, no limit, a year long: the operator's yes does not make them possible."""
    cfg = away_cfg()
    plan = _plan(cfg, at, **over)
    try:
        text = AW.question_text(plan)
    except (KeyError, TypeError, ValueError, AttributeError):
        text = "Open an away window?"
    ask_id = _asked(proj, cfg, at, plan, text=text)
    answer_open(proj, cfg, ask_id)
    _claims_open(proj, ask_id)
    _ignored(proj, cfg, at, "not one ddflow opens")


def _answer_by_hand(repo, ask_id: str, **over) -> None:
    row = E.get(state_of(repo), ask_id)
    EventLog(repo, "bot").append(
        "ask.answered",
        ask_id,
        {
            "id": ask_id, "outcome": AW.OPEN_IT, "answer": "", "digest": row["digest"],
            "by": "harness:me", "role": "operator", "via": "harness", "human": True, "coded": False,
            "source": "credential", "level": 2, "proof": "toolu_made_up", **over,
        },
    )  # fmt: skip


@pytest.mark.parametrize(
    ("over", "because"),
    [
        ({}, "no longer proves it"),
        ({"via": "cli", "source": "terminal", "level": 1, "proof": ""}, "keeps no record"),
        ({"via": "terminal", "source": "terminal", "level": 4}, "keeps no record"),
        ({"via": "policy", "source": "policy", "policy": True}, "keeps no record"),
        ({"human": False}, "not recorded as a person's"),
        ({"digest": "0" * 64}, "did not ask the operator"),
    ],
)
def test_an_answer_written_by_hand(proj, at, over, because):
    cfg = away_cfg()
    ask_id = _asked(proj, cfg, at, _plan(cfg, at))
    _answer_by_hand(proj, ask_id, **over)
    _claims_open(proj, ask_id)
    _ignored(proj, cfg, at, because)


def test_a_real_terminal_answer_opens_nothing_either(proj, at):
    """Nothing tells it from one an agent wrote (`test_an_answer_written_by_hand`)."""
    cfg = away_cfg()
    ask_id = _asked(proj, cfg, at, _plan(cfg, at))
    me = A.resolve_actor(cfg, "me")
    E.answer(
        EventLog(proj, "me"), cfg, ask_id, AW.OPEN_IT, actor=me,
        digest=E.get(state_of(proj), ask_id)["digest"],
    )  # fmt: skip
    with pytest.raises(AW.NotOpened, match="chat"):
        AW.open_with(EventLog(proj, "bot"), cfg, ask_id)
    assert not _fires(proj, cfg)


def test_an_answer_opens_no_window_after_the_operator_ended_it(proj, at):
    cfg = away_cfg()
    ask_id = opened(proj, cfg, at, hours=8)
    at[0] += timedelta(minutes=1)
    AW.close(EventLog(proj, "me"))
    at[0] += timedelta(minutes=1)
    _claims_open(proj, ask_id)
    assert not _fires(proj, cfg)
    with pytest.raises(AW.NotOpened, match="ended"):
        AW.open_with(EventLog(proj, "bot"), cfg, ask_id)


def test_an_older_answer_kept_back_does_not_replace_a_newer_window(proj, at):
    """The agent sits on a wide window's answer and records it after a narrow one was opened."""
    cfg = away_cfg(conservative=["claim_unavailable"])
    log = EventLog(proj, "bot")
    wide = AW.ask(log, cfg, _plan(cfg, at), now=at[0].timestamp())
    answer_open(proj, cfg, wide.id)
    at[0] += timedelta(minutes=1)
    cfg.away.conservative = ["pins_regenerate"]
    narrow = opened(proj, cfg, at, hours=8)
    at[0] += timedelta(minutes=1)
    AW.open_with(log, cfg, wide.id)
    assert AW.current(state_of(proj), cfg).ask == narrow
    assert not _fires(proj, cfg)


def test_a_transcript_that_no_longer_holds_the_answer_closes_the_window(proj, at, monkeypatch):
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    monkeypatch.setitem(E.LEVEL_VERIFIERS, "harness", lambda row, c: False)
    _ignored(proj, cfg, at, "no longer proves it")


def test_losing_the_proof_of_a_narrow_window_does_not_bring_back_the_wide_one(
    proj, at, monkeypatch
):
    """An agent that deletes the newer answer's transcript gains nothing."""
    cfg = away_cfg(conservative=["claim_unavailable"])
    opened(proj, cfg, at, hours=20)
    assert _fires(proj, cfg)
    at[0] += timedelta(minutes=1)
    cfg.away.conservative = ["pins_regenerate"]
    narrow = opened(proj, cfg, at, hours=8)
    monkeypatch.setitem(E.LEVEL_VERIFIERS, "harness", lambda row, c: row["id"] != narrow)
    assert not _fires(proj, cfg)
    assert AW.current(state_of(proj), cfg) is None


def test_a_made_up_record_does_not_shut_the_operators_window(proj, at):
    cfg = away_cfg()
    ask_id = opened(proj, cfg, at, hours=8)
    at[0] += timedelta(minutes=1)
    _claims_open(proj, "Qnone")
    assert AW.current(state_of(proj), cfg).ask == ask_id


def test_doctor_does_not_go_on_about_a_window_that_is_over(proj, at, monkeypatch):
    """Transcripts are cleaned up in time: a finished window needs its proof no more."""
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    monkeypatch.setitem(E.LEVEL_VERIFIERS, "harness", lambda row, c: False)
    at[0] += timedelta(hours=9)
    assert AW.notes(state_of(proj), cfg, at[0].timestamp()) == []


def test_uses_given_back_by_hand_do_not_reset_the_limit_of_a_review_round():
    """`review_delta_triaged` counts its grants, whichever window armed it."""
    from ddflow.services.approvals import review_delta as RDL

    row = {"policy": True, "answered_by": "policy:review_delta_triaged", "subject": "s", "used": 0}
    assert RDL.granted(type("S", (), {"asks": {"Q1": row}})(), "s") == 1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("away.enabled", "true"), ("away.profile", "standard"), ("away.max_hours", "48"),
        ("away.conservative", '["complete_unavailable"]'), ("away.standard", '["claim_unavailable"]'),
        ("away.max_uses", "50"), ("away.repeat_max_days", "300"), ("away.timezone", "Asia/Tokyo"),
        ("away.until", "23:59"), ("away.start", "00:00"), ("away.days", '["daily"]'),
    ],
)  # fmt: skip
@pytest.mark.parametrize("local", [(), ("--local",)])
def test_an_agent_changes_no_away_setting(repo, key, value, local):
    from _templates import installed_project

    installed_project(repo)
    before = Config.load(repo).away
    code, _out, err = run_cli(repo, "config", "--set", key, value, *local, agent="bot")
    assert code == 3, err
    assert Config.load(repo).away == before


def test_the_proof_these_tests_use_is_not_taken_from_an_agent():
    """`WINDOW_PROOF` stands for a transcript only in this process; a made-up id fails above."""
    assert WINDOW_PROOF != "toolu_made_up"
