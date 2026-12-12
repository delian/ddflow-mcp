"""SC-operator-view: approved-but-unspent approvals and paused items that owe a person."""

from __future__ import annotations

from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import State
from ddflow.core.records import Item
from ddflow.services.digest import queue as Q

NOW = clock.epoch("2026-10-20T10:00:00+00:00")
H = 3600


def _ask(st, aid, *, state, answered_s_ago=0.0, outcome="", uses=1, used=0, item="T1", by="lane-a"):
    asks_of(st)[aid] = {
        "id": aid, "type": "approval", "subject": f"cmd:review:{item}:critic", "text": "x",
        "digest": "d", "options": [], "expires_at": clock.iso_at(NOW + 99 * H), "verb": "review",
        "tier": "T2", "min_level": 1, "uses": uses, "used": used, "use_ttl_s": 0, "canon": "",
        "requested_by": by, "requested_at": clock.iso_at(NOW - 5 * H), "state": state,
        "outcome": outcome, "answered_at": clock.iso_at(NOW - answered_s_ago) if answered_s_ago else "",
        "answered_by": "person",
    }  # fmt: skip


def _state() -> State:
    st = State()
    st.items["T1"] = Item(id="T1", kind="task", title="t1")
    return st


def _kinds(st):
    return {e.kind: e for e in Q.build(st, Config(), NOW).entries}


def test_an_approved_unspent_approval_lists_its_expiry_and_lane():
    st = _state()
    _ask(st, "Q1", state="answered", answered_s_ago=3000, outcome="approved")
    e = _kinds(st)["approval_unspent"]
    assert e.owner == "operator" and "Q1" in e.what and "lane-a" in e.what
    assert e.why == "lapses in 600s (3600s after the answer)"  # 3600 - 3000 seconds left
    assert e.command == "ddflow approvals ask Q1"
    assert e.detail["lapses_in_s"] == 600


def test_a_spent_or_lapsed_or_denied_approval_is_not_listed():
    st = _state()
    _ask(st, "Q1", state="answered", answered_s_ago=100, outcome="approved", used=1)  # spent
    _ask(st, "Q2", state="answered", answered_s_ago=4000, outcome="approved")  # lapsed
    _ask(st, "Q3", state="answered", answered_s_ago=100, outcome="denied")  # denied
    assert "approval_unspent" not in _kinds(st)


def test_a_paused_item_that_owes_an_approval_is_listed_with_who_and_why():
    st = _state()
    _ask(st, "Q9", state="pending")
    st.items["T1"].paused = {
        "note": "review round owed", "by": "lane-a", "at": clock.iso_at(NOW - H),
        "next": "resume", "owed": ["approval Q9", "rubber_duck"],
    }  # fmt: skip
    e = _kinds(st)["paused_owes"]
    assert e.owner == "operator" and "T1" in e.what and "lane-a" in e.what
    assert "approval Q9" in e.why and "review round owed" in e.why
    assert e.blocks == ("T1",) and e.command == "ddflow show T1"


def test_a_paused_item_owing_only_gates_waits_on_no_person():
    st = _state()
    st.items["T1"].paused = {
        "note": "n", "by": "a", "at": clock.iso_at(NOW - H), "owed": ["rubber_duck"]
    }  # fmt: skip
    assert "paused_owes" not in _kinds(st)


def test_a_paused_item_someone_holds_again_is_not_listed():
    from ddflow.core.records.items import Lease

    st = _state()
    st.items["T1"].paused = {"note": "n", "by": "a", "at": "t", "owed": ["approval Q9"]}
    st.items["T1"].lease = Lease(holder="b", acquired_at=NOW, renewed_at=NOW, ttl_s=1800)
    assert "paused_owes" not in _kinds(st)


def test_an_owed_approval_that_is_answered_or_unknown_waits_on_nobody():
    st = _state()
    _ask(st, "Q9", state="answered", answered_s_ago=10, outcome="denied")
    st.items["T1"].paused = {
        "note": "n",
        "by": "a",
        "at": "t",
        "owed": ["approval Q9", "approval Q0"],
    }
    assert "paused_owes" not in _kinds(st)


def test_an_expired_lease_does_not_hide_a_paused_item_owing_an_approval():
    from ddflow.core.records.items import Lease

    st = _state()
    _ask(st, "Q9", state="pending")
    st.items["T1"].paused = {
        "note": "n",
        "by": "a",
        "at": clock.iso_at(NOW - H),
        "owed": ["approval Q9"],
    }
    st.items["T1"].lease = Lease(
        holder="b", acquired_at=NOW - 7200, renewed_at=NOW - 7200, ttl_s=1800
    )
    assert "paused_owes" in _kinds(st)


def test_the_four_waits_list_together_oldest_or_most_urgent_first():
    """One pending approval, one approved-unspent about to lapse, one paused item awaiting an
    approval and one decision item: all four, each with its expiry or age and next command."""
    st = _state()
    _ask(st, "Q1", state="pending", item="T1")
    _ask(st, "Q2", state="answered", answered_s_ago=3500, outcome="approved", item="T1")
    _ask(st, "Q3", state="pending", item="T1")
    st.items["T1"].paused = {
        "note": "forced round owed", "by": "lane-a", "at": clock.iso_at(NOW - 2 * H),
        "owed": ["approval Q3"],
    }  # fmt: skip
    st.items["D1"] = Item(
        id="D1", kind="doc", title="DECIDE: pick", created_at=clock.iso_at(NOW - 9 * H)
    )
    entries = Q.build(st, Config(), NOW).entries
    kinds = [e.kind for e in entries]
    assert {"approval", "approval_unspent", "paused_owes", "decide"} <= set(kinds)
    unspent = next(e for e in entries if e.kind == "approval_unspent")
    assert unspent.detail["lapses_in_s"] == 100 and unspent.command == "ddflow approvals ask Q2"
    assert next(e for e in entries if e.kind == "paused_owes").command == "ddflow show T1"
    assert all(e.command for e in entries if e.kind in ("approval", "decide"))
    ages = [e.age_s for e in entries]
    assert [e.id for e in entries] == [e.id for e in sorted(entries, key=Q._order)]
    assert max(ages) >= 9 * H  # the decision, oldest of the four
