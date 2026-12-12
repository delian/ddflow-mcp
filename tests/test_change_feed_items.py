"""SC-reasoned-change-feed: item state transitions with their reason, collapsed per item."""

from __future__ import annotations

from ddflow.core.events import Event
from ddflow.services import changefeed as CF

READER = "reader"


def _ev(n, kind, subject, agent, **data):
    e = Event(
        kind=kind,
        subject=subject,
        data=data,
        agent=agent,
        lamport=n,
        ts=f"2026-12-09T10:{n:02d}:00Z",
    )
    return Event(**{**e.__dict__, "id": e.compute_id()})


def _feed(events, since=0, **kw):
    return CF.item_transitions(events, since, exclude_agent=READER, **kw)


def _b7744():
    return [
        _ev(1, "item.started", "fix-B7744f0e9b3", "triage-large-b-2"),
        _ev(2, "gate.recorded", "fix-B7744f0e9b3", "triage-large-b-2", gate="critic"),
        _ev(
            3, "item.paused", "fix-B7744f0e9b3", "triage-large-b-2",
            note="review round owed", next="resume", owed=["approval Q1", "rubber_duck"],
        ),
        _ev(4, "lease.released", "fix-B7744f0e9b3", "triage-large-b-2", note="paused"),
    ]  # fmt: skip


def test_the_b7744_sequence_collapses_to_one_reasoned_line():
    (e,) = _feed(_b7744())
    assert e.kind == "item" and e.id == "fix-B7744f0e9b3" and e.by == "triage-large-b-2"
    assert e.verb == "paused and released"
    assert e.line() == (
        "item fix-B7744f0e9b3 paused and released by triage-large-b-2: "
        "review round owed (approval pending)"
    )


def test_one_line_per_item_whatever_the_number_of_transitions():
    events = [
        *_b7744(),
        _ev(5, "item.started", "fix-B7744f0e9b3", "other"),
        _ev(6, "item.started", "T2", "other"),
        _ev(7, "item.blocked", "T2", "other", reason="waiting on vendor"),
    ]
    feed = _feed(events)
    assert len(feed) == 2 and sorted(e.id for e in feed) == ["T2", "fix-B7744f0e9b3"]
    got = {e.id: e for e in feed}
    assert got["fix-B7744f0e9b3"].verb == "started"  # the newest transition stands
    assert got["T2"].verb == "blocked" and "waiting on vendor" in got["T2"].summary


def test_merged_completed_abandoned_and_released_each_name_their_reason():
    ev = [
        _ev(1, "worktree.merged", "A", "x", sha="abcdef1234567890"),
        _ev(2, "item.completed", "B", "x", sha="s"),
        _ev(3, "item.abandoned", "C", "x", reason="superseded by D"),
        _ev(4, "lease.released", "E", "x", note="wrong item"),
    ]
    got = {e.id: e for e in _feed(ev)}
    assert got["A"].verb == "merged" and "abcdef123456" in got["A"].summary
    assert got["B"].verb == "completed"
    assert got["C"].verb == "abandoned" and "superseded by D" in got["C"].summary
    assert got["E"].verb == "released" and "wrong item" in got["E"].summary


def test_the_readers_own_changes_and_older_events_are_left_out():
    ev = [_ev(1, "item.started", "T1", READER), _ev(2, "item.started", "T2", "other")]
    assert [e.id for e in _feed(ev)] == ["T2"]
    assert _feed(ev, since=2) == []


def test_the_summary_is_one_clean_line_and_the_feed_is_bounded():
    ev = [_ev(1, "item.blocked", "T1", "x", reason="a\nb\x1b[2J " + "z" * 500)]
    (e,) = _feed(ev)
    assert "\n" not in e.line() and len(e.summary) <= 160
    assert not any(ord(c) < 32 for c in e.line())
    many = [_ev(i, "item.started", f"T{i}", "x") for i in range(1, 30)]
    assert len(_feed(many, limit=5)) == 5


def test_old_pause_events_without_next_or_owed_render():
    ev = [_ev(1, "item.paused", "T1", "x", note="old note")]
    (e,) = _feed(ev)
    assert e.verb == "paused" and e.summary == "old note"


def test_the_brief_door_lists_the_reasoned_transition_once(tmp_path):
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services import hookdoors as HD

    (tmp_path / ".ddflow").mkdir()
    a, b = EventLog(tmp_path, "agent-a"), EventLog(tmp_path, "agent-b")
    cfg = Config.load(tmp_path)
    st = fold(b.read_all(), strict=False)
    assert HD.brief_section(tmp_path, b, cfg, st, "agent-b") == ""  # fresh: the brief is the state
    a.append("item.started", "T1", {})
    a.append("item.paused", "T1", {"note": "review round owed", "owed": ["approval Q1"]})
    a.append("lease.released", "T1", {"note": "paused"})
    text = HD.brief_section(tmp_path, b, cfg, fold(b.read_all(), strict=False), "agent-b")
    assert "Changed since you last looked (1)" in text
    assert 'kind="item" id="T1"' in text
    assert "paused and released by agent-a: review round owed (approval pending)" in text
    assert HD.brief_section(tmp_path, b, cfg, st, "agent-b") == ""  # delivered once


def test_a_release_by_another_agent_is_not_attributed_to_the_pauser():
    ev = [
        _ev(1, "item.paused", "T1", "alice", note="review round owed"),
        _ev(2, "lease.released", "T1", "bob", note="handoff"),
    ]
    (e,) = _feed(ev)
    assert e.by == "alice" and e.verb == "paused (released by bob)" and e.lamport == 2


def test_the_releasing_agents_name_is_cleaned_in_the_verb():
    ev = [
        _ev(1, "item.paused", "T1", "alice", note="n"),
        _ev(2, "lease.released", "T1", "bob\x1b[2J\nforged", note="h"),
    ]
    (e,) = _feed(ev)
    assert not any(ord(c) < 32 for c in e.line()) and "released by bob" in e.verb
