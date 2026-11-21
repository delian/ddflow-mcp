"""A lane that stops saying work is still running has made NO CLAIM unless a live pid is
recorded (VR-verify-filed (a); rule r-never-trust-reports, DX-health-orphan-wait's probe)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lanes_fixture import T0, Log, build_inputs

from ddflow.services import lanes as LN
from ddflow.services.lanes.render import render_ledger

NOW = T0 + 5000


def _lane_log(summary: str) -> Log:
    g = Log()
    g.task("F1", "f1.py")
    g.claim("lane-fil", "F1", T0, "f1.py")
    g.add("session.started", "s1", "lane-fil", T0)
    g.add("session.ended", "s1", "lane-fil", T0 + 100, summary=summary)
    return g


def _build(g: Log, live=None):
    st, cfg, plan = build_inputs(g.events, NOW)
    return LN.build(g.events, st, cfg, NOW, plan, probe=live), st, cfg


def test_waiting_on_background_work_with_no_live_pid_is_no_claim():
    (lane,), _, _ = _build(_lane_log("waiting on background work to file 15 tasks"))
    assert lane.claim.startswith("no claim made")
    assert "'waiting on'" in lane.claim or "'background'" in lane.claim
    assert "no claim made" in render_ledger([lane], NOW)


def test_a_live_pid_for_the_item_means_a_claim_is_made():
    (lane,), _, _ = _build(_lane_log("waiting on background work"), live=lambda item: item == "F1")
    assert lane.claim == ""


def test_a_summary_with_no_such_words_is_not_flagged():
    (lane,), _, _ = _build(_lane_log("filed T1 and T2, read back with ddflow show"))
    assert lane.claim == ""


def test_the_phrases_are_a_knob_and_empty_turns_it_off():
    g = _lane_log("waiting on background work")
    st, cfg, plan = build_inputs(g.events, NOW)
    cfg.verify.no_claim_phrases = []
    (lane,) = LN.build(g.events, st, cfg, NOW, plan)
    assert lane.claim == ""


def test_a_stale_claim_is_cleared_when_a_live_pid_is_found():
    from ddflow.services.lanes.ledger import with_no_claim

    g = _lane_log("waiting on background work")
    (lane,), st, cfg = _build(g)
    assert lane.claim
    (again,) = with_no_claim([lane], st, cfg, probe=lambda item: True)
    assert again.claim == ""


def test_an_earlier_note_is_not_the_lanes_last_words():
    g = Log()
    g.task("F1", "f1.py")
    g.claim("lane-fil", "F1", T0, "f1.py")
    g.add("session.started", "s1", "lane-fil", T0)
    g.add("session.note", "s1", "lane-fil", T0 + 10, text="started a background job")
    g.add("session.note", "s1", "lane-fil", T0 + 20, text="the job finished, all filed")
    g.add("session.ended", "s1", "lane-fil", T0 + 100, summary="")
    (lane,), _, _ = _build(g)
    assert lane.claim == ""
