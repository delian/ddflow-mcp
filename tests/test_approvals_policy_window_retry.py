"""Window lapse, standing verbs and the retry rule of the standing approval policy (split from test_approvals_policy.py)."""

from __future__ import annotations

import sys
from pathlib import Path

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
    first = C.operator_gate(log, cfg, canon)
    assert first.ok  # opens the window, anchored now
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


def test_a_later_standing_fire_reopens_a_window_the_opening_fire_has_lapsed(
    proj,
    monkeypatch,
):
    """B06c0d7b617: the window anchors at the LATEST in-scope standing fire, not the first. A
    second standing fire still within the window re-anchors it, so once the OPENING fire is past
    `standing_window_s` the window is open at the second fire's anchor -- the old ``min`` anchor
    would have left it permanently closed."""
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_window_s=120)
    first = C.operator_gate(log, cfg, canon)
    assert first.ok  # the opening fire opens the window, anchored now
    frozen[0] = frozen[0] + timedelta(seconds=60)  # still within standing_window_s
    second = C.operator_gate(log, cfg, canon)
    assert second.ok  # a later fire re-anchors the window (max anchored), never locked at the first
    # Past standing_window_s of the OPENING fire, but within it of the second: the window is
    # open at the latest fire (so this fires) and would have lapsed at the first (min would fail).
    frozen[0] = frozen[0] + timedelta(seconds=cfg.approvals.standing_window_s - 30)
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["via"] == "policy"


def test_standing_verbs_scopes_what_the_window_covers(proj, monkeypatch):
    _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    canon = Canon(verb="complete.force", agent="bot", item="T1", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99, standing_verbs=["claim.force"])
    assert not C.operator_gate(log, cfg, canon).ok  # complete.force is outside the window's scope


def test_skip_after_unavailable_is_window_gated_too(proj, monkeypatch):
    from datetime import timedelta

    frozen = _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    cfg = _cfg(policy=["skip_after_unavailable"], policy_max_uses=99)
    assert C.operator_gate(log, cfg, _canon(proj, log)).ok  # opens the window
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
    assert cfg.approvals.policy == []  # the retry rule is NOT a `policy` list entry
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
