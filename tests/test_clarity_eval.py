"""SC-clarity-eval: replay the 2026-12-09 triage run and show no state without a reason.

One recorded log, built event by event: lanes killed mid-way, items paused and released with an
owed round, an approval about to lapse, parked work discarded. The assertions are the acceptance
of P-status-clarity: every item and lane renders a reason (or 'unknown: no event', counted), the
operator view lists the owed items, the change feed names the transitions, and the count of
items without a reason is zero for events written after the feature.
"""

from __future__ import annotations

import json

from lanes_fixture import T0, Log, build_inputs, iso

from ddflow.core import clock
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.services import changefeed as CF
from ddflow.services import lanes as LN
from ddflow.services import why_not_running as W
from ddflow.services.digest import queue as DQ
from ddflow.services.lanes import states as S

NOW = T0 + 6000  # every lease has lapsed by now


def _put(g: Log, kind: str, subject: str, agent: str, t: float, data: dict) -> None:
    """`Log.add` with a data dict (a data field named `subject` would clash with its argument)."""
    e = Event(
        kind=kind, subject=subject, data=data, agent=agent, lamport=len(g.events) + 1, ts=iso(t)
    )
    g.events.append(Event(**{**e.__dict__, "id": e.compute_id()}))


def _triage_run() -> Log:
    g = Log()
    for tid in ("A", "B", "C", "D", "E", "F"):
        g.task(tid, f"{tid.lower()}.py")
    # A: paused and released, a review round owed behind a pending approval
    g.claim("triage-1", "A", T0, "a.py")
    g.add(
        "item.paused", "A", "triage-1", T0 + 100,
        note="review round owed", next="resume with ddflow claim A",
        owed=["approval Qpend", "rubber_duck"], holder="triage-1",
    )  # fmt: skip
    g.release("triage-1", "A", T0 + 101)
    _put(
        g, "ask.requested", "Qpend", "triage-1", T0 + 102,
        {
            "id": "Qpend", "type": "approval", "verb": "review", "subject": "cmd:review:A:critic",
            "text": "one more round", "canon": json.dumps({"item": "A", "verb": "review"}),
            "expires_at": iso(NOW + 9999), "uses": 1, "use_ttl_s": 0,
        },
    )  # fmt: skip
    # B: an approval a person gave an hour ago that nobody spent yet
    g.claim("triage-2", "B", T0, "b.py")
    g.release("triage-2", "B", T0 + 50)
    _put(
        g, "ask.requested", "Qspent", "triage-2", T0 + 60,
        {
            "id": "Qspent", "type": "approval", "verb": "review", "subject": "cmd:review:B:critic",
            "text": "t", "canon": "{}", "expires_at": iso(NOW + 9999), "uses": 1, "use_ttl_s": 0,
        },
    )  # fmt: skip
    _put(
        g,
        "ask.answered",
        "Qspent",
        "boss",
        NOW - 600,
        {"id": "Qspent", "outcome": "approved", "by": "boss", "digest": "", "answer": ""},
    )
    # C: a lane killed mid-gate (no pause, no release, no end record)
    g.claim("triage-3", "C", T0, "c.py")
    g.add("gate.started", "C", "triage-3", T0 + 300, gate="unit_tests")
    # D: parked work that a person discarded
    g.add(
        "lane.parked", "D", "sys", T0 + 10, holder="triage-4", reason="lease broken",
        cause="break", worktree="/wt/d", branch="ddflow/D", restore={"kind": "item", "target": "C"},
    )  # fmt: skip
    g.add("lane.discarded", "D", "boss", T0 + 20, by="boss", reason="work is dead")
    # E: a lane that stopped on its own and wrote its exit report
    g.claim("triage-5", "E", T0, "e.py")
    g.add(
        "lane.exit_reported", "triage-5", "triage-5", T0 + 400, lane="triage-5",
        items=[{"item": "E", "decision": "left", "why": "tokens out", "owed": []}],
        last_step="item.started",
    )  # fmt: skip
    # F: an item given up
    g.add("item.abandoned", "F", "boss", T0 + 30, reason="superseded", kind="task")
    return g


def _inputs():
    g = _triage_run()
    st, cfg, plan = build_inputs(g.events, NOW)
    return g, st, cfg, plan


def test_every_item_renders_a_reason_and_none_is_unknown():
    g, st, cfg, _plan = _inputs()
    cov = W.coverage(st, cfg, g.events, now=NOW)
    assert cov["unknown"] == 0 and cov["unknown_items"] == []
    assert cov["explained"] == 6  # A-F: each of the six items has a reason, E included
    assert W.derive(st, cfg, g.events, "E", now=NOW)["kind"] == "lapsed"
    kinds = {i: W.derive(st, cfg, g.events, i, now=NOW)["kind"] for i in "ABCDF"}
    assert kinds == {
        "A": "paused", "B": "released", "C": "lapsed", "D": "discarded", "F": "abandoned"
    }  # fmt: skip
    a = W.derive(st, cfg, g.events, "A", now=NOW)["line"]
    assert "review round owed" in a and "approval Qpend" in a and "lease released by" in a


def test_an_item_with_no_event_that_explains_it_is_counted_unknown():
    g = Log()
    g.add("task.added", "X", "lead", T0, title="x", body="", globs=[], needs=[], kind="task")
    g.add("item.started", "X", "ghost", T0 + 1)  # RUNNING, but no lease and no pause/release
    st, cfg, _ = build_inputs(g.events, NOW)
    w = W.derive(st, cfg, g.events, "X", now=NOW)
    assert w["kind"] == "unknown" and w["line"] == "unknown: no event"
    cov = W.coverage(st, cfg, g.events, now=NOW)
    assert cov["unknown"] == 1 and cov["unknown_items"] == ["X"]


def test_every_stopped_lane_renders_an_exit_report_and_no_reason_unknown():
    g, st, cfg, plan = _inputs()
    lanes = LN.build(g.events, st, cfg, NOW, plan)
    stopped = [ln for ln in lanes if ln.state in S.STOPPED]
    assert stopped and all(ln.exit_report for ln in stopped)
    text = LN.render_ledger(lanes, NOW)
    assert "reason unknown" not in text
    killed = next(ln for ln in lanes if ln.name == "triage-3")
    assert "exit report (derived)" in killed.exit_report and "unit_tests" in killed.exit_report
    wrote = next(ln for ln in lanes if ln.name == "triage-5")
    assert "left E (tokens out)" in wrote.exit_report


def test_the_operator_view_lists_the_owed_items():
    _g, st, cfg, _plan = _inputs()
    entries = DQ.build(st, cfg, NOW).entries
    by_kind = {}
    for e in entries:
        by_kind.setdefault(e.kind, []).append(e)
    assert [e.id for e in by_kind["paused_owes"]] == ["paused_owes:A"]
    assert "approval Qpend" in by_kind["paused_owes"][0].why
    (unspent,) = by_kind["approval_unspent"]
    assert "Qspent" in unspent.what and unspent.detail["lapses_in_s"] == 3000
    assert any(e.id == "Qpend" or "Qpend" in e.command for e in by_kind["approval"])


def test_the_change_feed_names_each_transition_with_its_reason():
    g, _st, _cfg, _plan = _inputs()
    entries = CF.item_transitions(g.events, 0, exclude_agent="reader")
    assert len(entries) == len({e.id for e in entries})  # one line per item, however many events
    feed = {e.id: e for e in entries}
    assert feed["A"].verb == "paused and released"
    assert feed["A"].summary == "review round owed (approval pending)"
    assert feed["F"].verb == "abandoned" and "superseded" in feed["F"].summary
    assert clock.epoch(feed["A"].at) > 0


def test_old_logs_without_the_new_events_still_get_a_reason_or_a_counted_unknown():
    g = Log()
    g.task("O", "o.py")
    g.claim("old-lane", "O", T0, "o.py")  # a pre-feature log: claim only, lease lapsed
    st, cfg, _ = build_inputs(g.events, NOW)
    cov = W.coverage(st, cfg, g.events, now=NOW)
    assert cov["unknown"] == 0 and cov["by_kind"]["lapsed"] == 1
    assert fold(g.events, strict=False).items["O"].lease is not None


def test_an_older_episodes_release_is_not_the_reason_a_reclaimed_item_has_no_lease():
    g = Log()
    g.task("R", "r.py")
    g.claim("a", "R", T0, "r.py")
    g.release("a", "R", T0 + 10)
    g.claim("b", "R", T0 + 20, "r.py")  # reclaimed, then its lease record vanished from the fold
    st, cfg, _ = build_inputs(g.events, NOW)
    st.items["R"].lease = None  # RUNNING with no lease: b left without a release
    w = W.derive(st, cfg, g.events, "R", now=NOW)
    assert w["kind"] == "unknown" and w["line"] == "unknown: no event"
