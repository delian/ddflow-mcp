"""Window lapse, standing verbs and the retry rule of the standing approval policy (split from test_approvals_policy.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from approvals_policy_support import (  # noqa: F401
    _a_person_fixture,
    _canon,
    _cfg,
    _complete,
    _frozen_clock,
    _only_unavailable_gate,
    _only_unavailable_repo,
    _person_only_baseline_red,
    _person_only_record,
    _proj_fixture,
    _record,
    _state,
    choose_window,
    open_window,
)

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.approvals import audit as AU
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E


def test_a_windowed_rule_stops_the_instant_the_window_lapses_and_a_person_is_asked(
    proj,
    monkeypatch,
):
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    claim = Canon(verb="claim.force", agent="bot", item="T1", state="s")
    cfg = _cfg(
        policy=["complete_unavailable", "claim_unavailable"],
        policy_max_uses=99,
        standing_window_s=120,  # window below use_ttl_s (3600): lapse must be the WINDOW, not the TTL
    )
    open_window(proj, cfg)
    first = C.operator_gate(log, cfg, canon)
    assert first.ok
    # `claim_unavailable` answers a vanished/lapsed HOLDER (B-claim-unavailable-fires-past-deps):
    # give T1 a lapsed lease (holder gone, TTL long past) so this claim.force is the takeover the
    # rule documents -- never a no-holder item, which the rule must refuse, not auto-approve.
    log.append(
        "lease.acquired",
        "T1",
        {"holder": "gone", "at": 0.0, "ttl_s": 1, "globs": ["t.py"]},
    )
    # A SECOND generic T2 refusal while the window is still open is also auto-approved ...
    still = C.operator_gate(log, cfg, claim)
    assert (
        still.ok and still.stamp["via"] == "policy" and still.stamp["policy"] == "claim_unavailable"
    )
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    after = C.operator_gate(log, cfg, canon)
    assert not after.ok and after.ask_id and "requested" in after.message  # a person is asked
    assert after.ask_id != first.ask_id  # a NEW, still-unanswered ask, not the opening one


def test_a_window_the_operator_never_opened_answers_nothing(proj):
    """Q2bc417a97d: only the operator opens the window; the first use of a rule no longer does."""
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    got = C.operator_gate(EventLog(proj, "bot"), _cfg(policy=["complete_unavailable"]), canon)
    assert not got.ok and got.ask_id
    assert PO.window_start(_state(proj), _cfg()) == 0.0


def test_use_never_extends_the_window(proj, monkeypatch):
    """Be779453216: every automatic approval started the window again, so in use it never ended. It
    ends at a fixed time counted from the operator's choice, and that time is said."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    open_window(proj, cfg)
    for used in (1, 2):  # at 0 s and at 119 s
        assert C.operator_gate(log, cfg, canon).ok
        line = PO.window_line(_state(proj), cfg, frozen[0].timestamp())
        assert "open until 2026-01-01T00:02:00" in line and f" {used} automatic" in line, line
        assert line in AU.findings(_state(proj), cfg, now=frozen[0].timestamp())
        assert line in AU.expiring_brief(_state(proj), cfg, now=frozen[0].timestamp())
        frozen[0] = frozen[0] + timedelta(seconds=119 if used == 1 else 1)
    assert not C.operator_gate(log, cfg, canon).ok, "120 s after the choice, used or not"
    assert PO.window_line(_state(proj), cfg, frozen[0].timestamp()) == ""


def test_the_line_counts_only_what_the_window_gave(proj, monkeypatch):
    """ddflow's own acceptance of a red base, and the retry rule, need no window: neither is one of
    its approvals."""
    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    cfg = _cfg(policy=["complete_unavailable"], standing_window_s=120)
    open_window(proj, cfg)
    for rule in ("baseline_red_auto", PO.RETRY_RULE_ID):
        canon = Canon(verb="approve.partial", agent="bot", item="T1", target=rule, state="s")
        PO.record_auto(log, cfg, canon, "accepted", rule)
    line = PO.window_line(_state(proj), cfg, frozen[0].timestamp())
    assert " 0 automatic approval(s)" in line, line


def test_a_hand_written_automatic_approval_never_reopens_the_window(proj, monkeypatch):
    """B74e98af992: such a row carries no proof, so it must not count for anything."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    open_window(proj, cfg)
    assert C.operator_gate(log, cfg, canon).ok
    frozen[0] = frozen[0] + timedelta(seconds=121)
    ask_id = C.operator_gate(log, cfg, canon).ask_id
    digest = asks_of(_state(proj))[ask_id]["digest"]
    log.append(
        "ask.answered",
        ask_id,
        {
            "id": ask_id, "digest": digest, "by": "policy:complete_unavailable", "human": False,
            "policy": True, "level": 1, "outcome": "approved", "via": "policy",
            "source": "policy", "role": "policy", "coded": False,
        },
    )  # fmt: skip
    assert asks_of(_state(proj))[ask_id]["policy"], "the premise"
    other = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s2")
    got = C.operator_gate(log, cfg, other)
    assert not got.ok and got.ask_id, "a person is asked"


def test_standing_verbs_scopes_what_the_window_covers(proj, monkeypatch):
    _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    canon = Canon(verb="complete.force", agent="bot", item="T1", state="s")
    open_window(proj)
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_verbs=["claim.force"])
    assert not C.operator_gate(log, cfg, canon).ok  # complete.force is outside the window's scope


def test_skip_after_unavailable_is_window_gated_too(proj, monkeypatch):
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    cfg = _cfg(policy=["skip_after_unavailable"], policy_max_uses=99)
    open_window(proj, cfg)
    assert C.operator_gate(log, cfg, _canon(proj, log)).ok
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    after = C.operator_gate(log, cfg, _canon(proj, log))
    assert not after.ok and after.ask_id  # skip_after_unavailable lapsed too


def test_after_n_refusals_the_next_is_auto_approved_and_notified(proj):
    log = EventLog(proj, "bot")
    cfg = _cfg(auto_approve_after_retries=2)
    last = None
    for s in ("r1", "r2"):  # two DISTINCT digests -> two asks the operator never answered
        last = _complete(proj, log, state=s)
        got = C.operator_gate(log, cfg, last)
        assert not got.ok and got.ask_id  # filed + refused, essentially: a person was asked
    canon = _complete(proj, log, state="r3")
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["via"] == "policy" and got.stamp["policy"] == "auto-after-retries"
    row = asks_of(_state(proj))[got.ask_id]
    assert row["policy"] is True and row["answered_by"] == "policy:auto-after-retries"
    assert row["digest"] == canon.digest()  # the request's digest is preserved
    assert row["notify"] == 2  # the notification record: the refused count that triggered it
    rows = AU.rows(_state(proj), cfg)
    assert any(r["approver"] == "policy:auto-after-retries" and r["notify"] for r in rows)
    assert any("auto-after-retries" in f and "refusal" in f for f in AU.findings(_state(proj), cfg))


def test_zero_retry_threshold_never_auto_approves(proj):
    log = EventLog(proj, "bot")
    assert Config().approvals.auto_approve_after_retries == 0  # ships OFF
    for s in ("a", "b", "c"):
        assert not C.operator_gate(log, Config(), _complete(proj, log, state=s)).ok
    assert not any(r["policy"] for r in asks_of(_state(proj)).values())


def test_an_unchanged_state_refiled_accumulates_so_the_threshold_is_reachable(proj):
    """Bf7c4b174ae: dedup returned the SAME pending ask for a re-file of an unchanged
    claim.force/complete.force, so `refusals` stayed at 1 and a live agent stuck on one state
    never reached `auto_approve_after_retries`. Each re-file of a retry verb while the
    threshold is armed is a NEW filing, so the count accumulates and the next filing fires."""
    log = EventLog(proj, "bot")
    cfg = _cfg(auto_approve_after_retries=2)
    canon = _complete(proj, log, state="digest-unchanged")  # the SAME digest every filing
    first = C.operator_gate(log, cfg, canon)
    second = C.operator_gate(log, cfg, canon)
    assert not first.ok and not second.ok
    assert first.ask_id != second.ask_id  # two DISTINCT filings, not one deduplicated ask
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["policy"] == "auto-after-retries"
    assert asks_of(_state(proj))[got.ask_id]["notify"] == 2


def test_the_retry_rule_fires_on_count_alone_not_the_window_or_the_policy_list(proj, monkeypatch):
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    cfg = _cfg(auto_approve_after_retries=1)
    assert PO.RETRY_RULE_ID not in cfg.approvals.policy  # the retry rule is NOT a `policy` entry
    assert not C.operator_gate(log, cfg, _complete(proj, log, state="r1")).ok  # asked, not answered
    # Advance PAST the standing window: a window-based (time-based) rule would have lapsed and
    # asked a person; the retry rule still fires, so the test refutes a window-based implementation.
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    got = C.operator_gate(log, cfg, _complete(proj, log, state="r2"))
    assert got.ok and got.stamp["policy"] == "auto-after-retries"  # COUNT-based, not time-based


def test_refusals_counts_unanswered_but_not_denied_or_withdrawn(proj):
    log = EventLog(proj, "bot")
    cfg = Config()
    canon = _complete(proj, log, state="r1")
    got = C.operator_gate(log, cfg, canon)
    assert not got.ok and got.ask_id  # filed + refused: a pending ask
    assert PO.refusals(_state(proj), canon) == 1
    E.withdraw(log, got.ask_id, actor=A.resolve_actor(cfg, "me"))
    assert PO.refusals(_state(proj), canon) == 0  # withdrawn is not a refusal
    canon2 = _complete(proj, log, state="r2")
    got2 = C.operator_gate(log, cfg, canon2)
    E.answer(
        log, cfg, got2.ask_id, "denied", actor=A.resolve_actor(cfg, "me"), digest=canon2.digest()
    )
    assert PO.refusals(_state(proj), canon2) == 0  # a denied ask WAS answered: not a refusal


def test_a_retry_answer_does_not_open_the_standing_window(proj, monkeypatch):
    _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    cfg = _cfg(auto_approve_after_retries=2)
    for s in ("r1", "r2"):
        assert not C.operator_gate(log, cfg, _complete(proj, log, state=s)).ok
    got = C.operator_gate(log, cfg, _complete(proj, log, state="r3"))
    assert got.ok and got.stamp["policy"] == "auto-after-retries"
    # the retry answer is COUNT-based and must never anchor the standing window for window rules
    assert PO.window_start(_state(proj), cfg) == 0.0


def test_the_window_choice_reopens_a_lapsed_window(proj, monkeypatch):
    """B6e5e17ccda: a lapsed window is not closed for good. Answering with the standing-window choice (``approvals attest`` of the
    window option) re-opens the window, so the operator can re-arm a lapsed window and the
    standing rules fire again."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    open_window(proj, cfg)
    assert C.operator_gate(log, cfg, canon).ok
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    after = C.operator_gate(log, cfg, canon)
    assert not after.ok and after.ask_id  # lapsed: a person is asked

    # The operator answers THAT ask with the standing-window choice: it re-opens the window,
    # re-anchoring `window_start` so a later standing fire auto-approves again.
    digest = asks_of(_state(proj))[after.ask_id]["digest"]
    choose_window(log, cfg, after.ask_id, digest)
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["via"] == "policy"  # the re-opened window auto-approves again


def test_a_plain_approve_never_reopens_the_window(proj, monkeypatch):
    """B6e5e17ccda: a plain approve (``window=False``) never re-anchors the window -- only the
    standing-window choice does, so a lapsed window stays lapsed unless the operator re-opens it.
    (The ``repo is not None`` gate on the window-choice answer lives in ``harness.attest``, which
    owns WHEN the window may be re-opened; that path is covered by the harness tests.)"""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    open_window(proj, cfg)
    first = C.operator_gate(log, cfg, canon)
    assert first.ok
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    after = C.operator_gate(log, cfg, canon)
    assert not after.ok and after.ask_id
    digest = asks_of(_state(proj))[after.ask_id]["digest"]
    E.answer(
        log,
        cfg,
        after.ask_id,
        "approved",
        actor=A.resolve_actor(cfg, "me"),
        digest=digest,
        window=False,
    )  # a plain approve never re-opens the window
    got = C.operator_gate(log, cfg, canon)
    assert not got.ok and got.ask_id  # still lapsed: a plain approve does not re-open


@pytest.mark.parametrize("via", ["cli", "signed"])
def test_a_channel_that_does_not_prove_the_choice_opens_nothing(proj, monkeypatch, via):
    """A terminal's answer is taken at its word and a signature binds the outcome only: a row that
    adds the window to either is no opening, however good the answer itself is."""
    monkeypatch.setitem(E.LEVEL_VERIFIERS, "signed", lambda row, cfg: True)
    cfg = _cfg(policy=["complete_unavailable"])
    log = EventLog(proj, "bot")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    ask_id = C.operator_gate(log, cfg, canon).ask_id
    E.answer(
        log, cfg, ask_id, "approved", actor=A.resolve_actor(cfg, "me"), digest=canon.digest(),
        via=via, window=True,
    )  # fmt: skip
    assert asks_of(_state(proj))[ask_id]["opened_window"], "the premise"
    assert PO.window_start(_state(proj), cfg) == 0.0


def test_a_revoked_choice_closes_the_window(proj):
    cfg = _cfg(policy=["complete_unavailable"])
    log = EventLog(proj, "bot")
    open_window(proj, cfg)
    chosen = next(r for r in asks_of(_state(proj)).values() if r["opened_window"])
    assert PO.window_start(_state(proj), cfg) > 0.0
    log.append("ask.withdrawn", chosen["id"], {"id": chosen["id"], "by": "me", "revoked": True})
    assert PO.window_start(_state(proj), cfg) == 0.0


@pytest.mark.parametrize("revoked,opens", [("newest", False), ("older", True)])
def test_an_earlier_choice_does_not_come_back_when_the_newest_is_revoked(
    proj, monkeypatch, revoked, opens
):
    """Two choices, a minute apart. Taking the last one back means: closed. Taking back the older
    one changes nothing, and a choice made after a revocation opens the window as ever."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    cfg = _cfg(policy=["complete_unavailable"], standing_window_s=3600)
    log = EventLog(proj, "bot")
    chosen: list[str] = []
    for _ in range(2):
        open_window(proj, cfg)
        chosen += [
            i for i, r in asks_of(_state(proj)).items() if r["opened_window"] and i not in chosen
        ]
        frozen[0] = frozen[0] + timedelta(seconds=60)
    assert len(chosen) == 2
    gone = chosen[1 if revoked == "newest" else 0]
    log.append("ask.withdrawn", gone, {"id": gone, "by": "me", "revoked": True})
    assert (PO.window_start(_state(proj), cfg) > 0.0) is opens
    frozen[0] = frozen[0] + timedelta(seconds=60)
    open_window(proj, cfg)
    assert PO.window_start(_state(proj), cfg) == frozen[0].timestamp()


def test_what_the_window_gave_before_a_revocation_stays_explained(proj, monkeypatch):
    """History is judged as it stood: `approvals why` asks when the window had been opened by then."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    cfg = _cfg(policy=["complete_unavailable"], standing_window_s=3600)
    log = EventLog(proj, "bot")
    open_window(proj, cfg)
    opened = frozen[0].timestamp()
    (chosen,) = (i for i, r in asks_of(_state(proj)).items() if r["opened_window"])
    frozen[0] = frozen[0] + timedelta(seconds=60)
    log.append("ask.withdrawn", chosen, {"id": chosen, "by": "me", "revoked": True})
    state = _state(proj)
    assert PO.window_start(state, cfg, at=opened + 30) == opened, "it was open then"
    assert PO.window_start(state, cfg, at=opened + 90) == PO.window_start(state, cfg) == 0.0


def test_a_hand_written_window_choice_never_reopens_the_window(proj, monkeypatch):
    """B490cd320a8: an agent appends an answer to its own request that claims the person chose
    `Approve + standing window`, with an invented proof. The row is worth nothing when it is spent,
    but its claim re-opened the window, so the standing rules approved for its whole length."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    open_window(proj, cfg)
    assert C.operator_gate(log, cfg, canon).ok
    opened = PO.window_start(_state(proj), cfg)
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s + 1)
    ask_id = C.operator_gate(log, cfg, canon).ask_id
    log.append(
        "ask.answered",
        ask_id,
        {
            "id": ask_id, "digest": asks_of(_state(proj))[ask_id]["digest"], "by": "harness:x",
            "human": True, "level": 2, "outcome": "approved", "via": "harness",
            "source": "credential", "role": "operator", "proof": "invented",
            "opened_window": True,
        },
    )  # fmt: skip
    assert asks_of(_state(proj))[ask_id]["opened_window"], "the premise: the row claims it"

    other = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s2")
    got = C.operator_gate(log, cfg, other)
    assert not got.ok and got.ask_id, "a person is asked"
    assert PO.window_start(_state(proj), cfg) == opened, "the claim is no opening"
