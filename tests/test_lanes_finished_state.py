"""B6416ba95fb: a proven ended run is not scheduled as an active or waiting lane.

The public ledger reads only recorded events and item state: no PID, worktree or process heuristic
can turn ambiguous evidence into a death sentence. ``lane.ended`` is the launched-lane completion
record; it is distinct from an optional control ``session.ended`` record.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanes_fixture import T0, Log, build_inputs

from ddflow.services import lanes as LN
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import states as S

NOW = T0 + 500


def _ended_run(
    *, terminal: bool = True, ready: bool = False, klass: str = EN.OK, released: bool = True
) -> Log:
    g = Log()
    g.task("L", "l.py")
    g.task("X", "x.py")
    g.task("B", "b.py")
    if ready:
        g.task("R", "r.py")
    g.claim("rec-a", "L", T0, "l.py")
    if terminal:
        g.complete("rec-a", "L", T0 + 1)
    if released:
        g.release("rec-a", "L", T0 + 2)
    g.add("lane.ended", "L", "supervisor", T0 + 3, lane="rec-a", item="L", **{"class": klass})
    g.claim("busy", "B", T0 + 4, "x.py")
    return g


def _lanes(g: Log, now: float = NOW):
    st, cfg, plan = build_inputs(g.events, now)
    return LN.build(g.events, st, cfg, now, plan)


@pytest.mark.parametrize("ready", [False, True], ids=["waits-on-glob", "idle-with-ready-work"])
def test_b6416ba95fb_final_completed_item_and_lane_end_is_finished(ready):
    lanes = {lane.name: lane for lane in _lanes(_ended_run(ready=ready))}
    assert lanes["rec-a"].state == S.STOPPED_DONE
    assert lanes["rec-a"].end_class == EN.OK
    assert lanes["rec-a"].ready == () and lanes["rec-a"].stalls == ()
    assert lanes["rec-a"].detail == "its recorded run ended"
    assert lanes["busy"].state == S.WORKING  # a different active role stays active


def test_b6416ba95fb_released_unfinished_work_is_ended_not_forced_done():
    (lane,) = [ln for ln in _lanes(_ended_run(terminal=False)) if ln.name == "rec-a"]
    assert lane.state == S.STOPPED_ENDED
    assert lane.end_class == EN.OK
    assert lane.ready == () and lane.stalls == ()


def test_b6416ba95fb_proven_end_stops_an_unreleased_open_item_lease():
    g = _ended_run(terminal=False, released=False)
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "L" and lane.state == S.STOPPED_ENDED
    assert lane.end_class == EN.OK


def test_b6416ba95fb_delayed_same_item_end_does_not_stop_a_live_reclaim():
    g = Log()
    g.task("L", "l.py")
    g.claim("rec-a", "L", T0, "l.py")
    g.release("rec-a", "L", T0 + 1)
    g.claim("rec-a", "L", T0 + 2, "l.py")
    g.add("lane.ended", "L", "supervisor", T0 + 3, lane="rec-a", item="L", **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "L" and lane.state == S.WORKING and lane.end_class == ""


def test_b6416ba95fb_reordered_shards_still_preserve_repeated_claim_history():
    g = Log()
    g.task("L", "l.py")
    g.claim("rec-a", "L", T0, "l.py")
    g.release("rec-a", "L", T0 + 1)
    g.claim("rec-a", "L", T0 + 2, "l.py")
    g.add("lane.ended", "L", "supervisor", T0 + 3, lane="rec-a", item="L", **{"class": EN.OK})
    st, cfg, plan = build_inputs(g.events, NOW)
    second = g.events[-3]  # end is last; acquisition precedes item.started immediately before it
    g.events.remove(second)
    g.events.insert(1, second)  # the t2 acquisition arrives before the t0 acquisition
    lane = next(ln for ln in LN.build(g.events, st, cfg, NOW, plan) if ln.name == "rec-a")
    assert lane.item == "L" and lane.state == S.WORKING and lane.end_class == ""


def test_b6416ba95fb_session_teardown_does_not_invalidate_a_run_end():
    g = _ended_run()
    g.add("session.ended", "historical-session", "rec-a", T0 + 4, summary="session closed")
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.state == S.STOPPED_DONE and lane.end_class == EN.OK


@pytest.mark.parametrize("kind", ["lane.assigned", "lane.chain.advanced", "lane.chain.ended"])
def test_chain_bookkeeping_keeps_a_proven_run_end(kind):
    g = _ended_run(ready=True)
    lane_name = "rec-a"
    if kind == "lane.assigned":
        g.add(kind, lane_name, lane_name, T0 + 10, controller="supervisor", chain=["R"])
    else:
        chain = ["R", "X"] if kind == "lane.chain.advanced" else ["R"]
        g.add(
            "lane.assigned", lane_name, "supervisor", T0 + 2, controller="supervisor", chain=chain
        )
        g.add(kind, lane_name, lane_name, T0 + 10, assignment=g.events[-1].id, item="R", cursor=1)

    lane = next(ln for ln in _lanes(g) if ln.name == lane_name)
    assert lane.state == S.STOPPED_DONE and lane.end_class == EN.OK
    assert lane.ready == () and lane.stalls == ()
    assert lane.assignment is not None
    assert lane.assignment.cursor == (0 if kind == "lane.assigned" else 1)


def test_b6416ba95fb_later_lane_activity_invalidates_an_older_run_end():
    g = _ended_run()
    g.add("lane.blocked", "G", "rec-a", T0 + 10, detail="waiting for a live holder")
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    # L is done, so the queue's stall is not this lane's wait (LR-lane-reporting)
    assert lane.state == S.IDLE and lane.end_class == ""
    assert lane.stalls


def test_b6416ba95fb_delayed_end_of_an_old_item_does_not_stop_its_replacement():
    g = Log()
    g.task("L", "l.py")
    g.task("N", "n.py")
    g.claim("rec-a", "L", T0, "l.py")
    g.claim("rec-a", "N", T0 + 1, "n.py")
    g.add("lane.ended", "L", "supervisor", T0 + 2, lane="rec-a", item="L", **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "N" and lane.state == S.WORKING and lane.end_class == ""


def test_b6416ba95fb_old_item_end_does_not_classify_a_stopped_replacement():
    g = Log()
    g.task("L", "l.py")
    g.task("N", "n.py")
    g.claim("rec-a", "L", T0, "l.py")
    g.claim("rec-a", "N", T0 + 1, "n.py")
    g.add("lane.ended", "L", "supervisor", T0 + 2, lane="rec-a", item="L", **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g, T0 + 5000) if ln.name == "rec-a")
    assert lane.item == "N" and lane.state == S.STOPPED_UNKNOWN
    assert lane.end_class == ""


def test_b6416ba95fb_delayed_first_a_end_does_not_stop_the_second_a_after_b():
    g = Log()
    g.task("A", "a.py")
    g.task("B", "b.py")
    g.claim("rec-a", "A", T0, "a.py")
    g.release("rec-a", "A", T0 + 1)
    g.claim("rec-a", "B", T0 + 2, "b.py")
    g.release("rec-a", "B", T0 + 3)
    g.claim("rec-a", "A", T0 + 4, "a.py")
    g.add("lane.ended", "A", "supervisor", T0 + 5, lane="rec-a", item="A", **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "A" and lane.state == S.WORKING and lane.end_class == ""


def test_b6416ba95fb_end_matches_the_selected_lease_not_the_newest_claim():
    g = Log()
    g.task("L", "l.py")
    g.task("N", "n.py")
    g.claim("rec-a", "L", T0, "l.py")
    g.claim("rec-a", "N", T0 + 1, "n.py")
    g.add("lease.renewed", "L", "rec-a", T0 + 2, holder="rec-a", at=T0 + 2)
    g.add("lane.ended", "N", "supervisor", T0 + 3, lane="rec-a", item="N", **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "L" and lane.state == S.WORKING and lane.end_class == ""


@pytest.mark.parametrize("released", [False, True], ids=["held", "released-completed"])
def test_b6416ba95fb_old_other_item_end_does_not_shadow_current_item_end(released):
    g = Log()
    g.task("A", "a.py")
    g.task("B", "b.py")
    g.claim("rec-a", "A", T0, "a.py")
    g.release("rec-a", "A", T0 + 1)
    g.claim("rec-a", "B", T0 + 2, "b.py")
    if released:
        g.complete("rec-a", "B", T0 + 3)
        g.release("rec-a", "B", T0 + 4)
    for item, ts in (("B", T0 + 5), ("A", T0 + 6)):
        g.add("lane.ended", item, "supervisor", ts, lane="rec-a", item=item, **{"class": EN.OK})
    lane = next(ln for ln in _lanes(g, NOW) if ln.name == "rec-a")
    assert lane.item == "B"
    assert lane.state == (S.STOPPED_DONE if released else S.STOPPED_ENDED)
    assert lane.end_class == EN.OK


def test_b6416ba95fb_an_older_end_does_not_stop_the_newer_ownership_epoch():
    g = _ended_run()
    g.task("N", "n.py")
    g.claim("rec-a", "N", NOW - 20, "n.py")
    lane = next(ln for ln in _lanes(g) if ln.name == "rec-a")
    assert lane.item == "N" and lane.state == S.WORKING
    assert lane.end_class == ""


def test_b6416ba95fb_unchecked_end_evidence_does_not_fabricate_a_stop():
    lane = next(ln for ln in _lanes(_ended_run(klass=EN.UNCHECKED)) if ln.name == "rec-a")
    assert lane.state not in (S.STOPPED_DONE, S.STOPPED_ENDED, S.GONE)
    assert lane.end_class == ""


def test_b6416ba95fb_lane_attribution_does_not_erase_supervisor_recency():
    g = _ended_run()
    g.session("supervisor", "control", T0)
    lane = next(ln for ln in _lanes(g) if ln.name == "supervisor")
    assert lane.last_event == T0 + 3 and lane.session == "control"


def test_b6416ba95fb_unresolved_dependency_waits_remain_waiting():
    g = Log()
    g.task("Z", "z.py")
    g.task("W", "w.py", needs="Z")
    g.claim("owner", "Z", T0, "z.py")
    g.claim("dependent", "W", T0 + 1, "w.py")
    g.release("dependent", "W", T0 + 2)
    lane = next(ln for ln in _lanes(g) if ln.name == "dependent")
    assert lane.state == S.WAIT_DEP and lane.ready == ()


def test_b6416ba95fb_control_session_end_preserves_released_unfinished_work():
    g = Log()
    g.task("L", "l.py")
    g.session("master", "s1", T0, ended=T0 + 3)
    g.claim("master", "L", T0 + 1, "l.py")
    g.release("master", "L", T0 + 2)
    (lane,) = _lanes(g)
    assert lane.state == S.STOPPED_ENDED


@pytest.mark.parametrize(
    ("silence_s", "expected"),
    [(7199, S.STOPPED_DONE), (7200, S.GONE)],
    ids=["inside-ghost-ttl", "at-ghost-ttl"],
)
def test_b6416ba95fb_lane_end_respects_the_normal_ghost_ttl(silence_s, expected):
    now = T0 + 20_000
    g = _ended_run()
    g.release("rec-a", "L", now - silence_s - 1)
    g.add(
        "lane.ended", "L", "supervisor", now - silence_s, lane="rec-a", item="L", **{"class": EN.OK}
    )
    lane = next(ln for ln in _lanes(g, now) if ln.name == "rec-a")
    assert lane.state == expected
