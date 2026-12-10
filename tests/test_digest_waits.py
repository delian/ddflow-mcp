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
    assert "lapses in" in e.why and "600" in e.why  # 3600 - 3000 seconds left
    assert e.command == "ddflow approvals ask Q1" or "Q1" in e.command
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
