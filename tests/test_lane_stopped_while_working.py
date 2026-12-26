"""B-lane-shown-stopped-while-working: what a lane does after its lease or session ended counts.

`impl-contain` and `impl-pinguard` were resumed, spent approvals and ran gates without renewing
their old lease, and `ddflow lanes` showed them stopped for hours. Whoever believes that starts a
second agent in the same worktree.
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

HOUR = 3600
#: Long after the claim: the lease (1800 s) has lapsed and the last heartbeat is stale.
NOW = T0 + 9 * HOUR


def _lane(g: Log, now: float = NOW, probe=None):
    st, cfg, plan = build_inputs(g.events, now)
    lanes = LN.build(g.events, st, cfg, now, plan, probe=probe)
    return next(ln for ln in lanes if ln.name == "lane")


def _claimed(*, ended: float = 0.0) -> Log:
    g = Log()
    g.task("L", "l.py")
    g.session("lane", "s1", T0 - 10, ended=ended, tool="claude-code", model="opus")
    g.claim("lane", "L", T0, "l.py")
    return g


def test_a_lane_that_did_nothing_since_its_lease_ran_out_is_stopped():
    assert _lane(_claimed()).state == S.STOPPED_UNKNOWN


@pytest.mark.parametrize(
    "kind",
    [
        "gate.passed",
        "gate.started",
        "review.triaged",
        "ask.consumed",
        "session.prompt",
        "bug.found",
    ],
)
def test_a_lane_whose_lease_ran_out_works_while_it_does_something(kind):
    g = _claimed()
    g.add(kind, "L", "lane", NOW - 300, gate="ci", id="Q1", text="go on", summary="s")
    lane = _lane(g)
    assert lane.state == S.WORKING
    assert "ddflow heartbeat L" in lane.detail, "and is told that its lease is gone"
    assert lane.exit_report == "" and lane.remedy == ""


def test_work_that_is_long_ago_revives_nothing():
    g = _claimed()
    g.add("gate.passed", "L", "lane", T0 + HOUR, gate="ci")
    assert _lane(g).state == S.STOPPED_UNKNOWN


@pytest.mark.parametrize("claimed_again", [False, True])
def test_a_lane_resumed_after_its_session_ended_works(claimed_again):
    g = _claimed(ended=T0 + 100)
    if not claimed_again:
        g.release("lane", "L", T0 + 100)
    assert _lane(g).state in (S.STOPPED_ENDED, S.GONE)
    g.add("session.prompt", "s1", "lane", NOW - 300, text="go on")
    lane = _lane(g)
    assert lane.state == S.WORKING and lane.item == "L"


@pytest.mark.parametrize("kind", ["gate.passed", "gate.failed", "gate.partial"])
def test_a_gate_that_finishes_after_the_session_ended_is_no_resume(kind):
    """It ran in the background and says nothing about the agent."""
    g = _claimed(ended=NOW - 600)
    g.beat("lane", "L", NOW - 700)
    g.add(kind, "L", "lane", NOW - 300, gate="ci")
    assert _lane(g).state == S.STOPPED_ENDED


@pytest.mark.parametrize(
    ("kind", "agent"),
    [
        ("lease.released", "lane"),
        ("lane.exit_reported", "lane"),
        ("item.paused", "lane"),
        ("controller.heartbeat", "lane"),
        ("task.updated", "lane"),
        ("ask.answered", "lane"),  # recorded under its name, but a person's or a rule's act
        ("gate.passed", "another"),
    ],
)
def test_bookkeeping_and_other_agents_revive_nothing(kind, agent):
    g = _claimed(ended=NOW - 600)
    g.add(kind, "L", agent, NOW - 300, gate="ci", holder="lane", lane="lane", items=[], title="t")
    assert _lane(g).state in S.STOPPED


def test_a_process_that_still_runs_for_the_item_keeps_the_lane_working():
    g = _claimed()
    assert _lane(g, probe=lambda item: item == "L").state == S.WORKING
    assert _lane(g, probe=lambda item: False).state == S.STOPPED_UNKNOWN


def test_a_recorded_expiry_outweighs_the_work_before_it_and_not_the_work_after_it():
    """A sweep looked at the lane and found it gone."""
    g = _claimed()
    g.task("M", "m.py")
    g.claim("lane", "M", T0 + 1, "m.py")
    g.add("gate.started", "L", "lane", NOW - 700, gate="ci")
    g.add("lease.expired", "M", "sweeper", NOW - 600, holder="lane", reason="swept: no sign")
    assert _lane(g).state == S.STOPPED_UNKNOWN
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    assert _lane(g).state == S.WORKING


@pytest.mark.parametrize("does_something", [False, True])
def test_a_lane_that_lost_its_item_to_another_does_not_work_on_it(does_something):
    """The process that runs for the item is the other lane's. If it does something, it is there and
    free: "stopped" would offer to resume an item that another lane holds."""
    g = _claimed(ended=NOW - 900)
    g.release("lane", "L", NOW - 900)
    g.claim("other", "L", NOW - 800, "l.py")
    if does_something:
        g.add("session.prompt", "s1", "lane", NOW - 300, text="go on")
    lane = _lane(g, probe=lambda item: item == "L")
    if does_something:
        assert lane.state in S.FREE
    else:
        assert lane.state == S.STOPPED_ENDED


def test_a_recorded_run_end_stands():
    """The supervisor saw the run end: a gate it left behind does not bring it back."""
    g = _claimed()
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    g.add("gate.passed", "L", "lane", NOW - 300, gate="ci")
    assert _lane(g, probe=lambda _item: True).state in S.STOPPED


@pytest.mark.parametrize("held", [True, False])
def test_a_lane_resumed_after_its_recorded_end_works(held):
    """What only an agent starts, after the end the supervisor saw: another run of it."""
    g = _claimed()
    g.beat("lane", "L", NOW - 900)
    if not held:
        g.session("lane", "s2", NOW - 890, ended=NOW - 650)
        g.release("lane", "L", NOW - 640)
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    assert _lane(g).state == S.STOPPED_ENDED
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    lane = _lane(g)
    assert lane.state == S.WORKING and lane.end_class == ""


@pytest.mark.parametrize("touches_it_again", [False, True])
def test_a_lane_is_not_said_to_work_on_what_it_gave_back_long_ago(touches_it_again):
    """A coordinator that gave its item back weeks ago and talks on: it is there, and free."""
    later = NOW + 5 * 24 * HOUR
    g = _claimed()
    g.release("lane", "L", T0 + HOUR)
    g.session("lane", "s2", later - 7200, ended=later - 900)
    g.add("task.updated", "L", "lane", later - 800, title="t")
    g.add("session.prompt", "s2", "lane", later - 300, text="go on")
    if touches_it_again:
        g.add("gate.started", "L", "lane", later - 200, gate="ci")
    lane = _lane(g, later)
    if touches_it_again:
        assert lane.state == S.WORKING
    else:
        assert lane.state in S.FREE and "works on" not in lane.detail


@pytest.mark.parametrize("starts_session", [False, True])
def test_a_lane_resumed_after_a_recorded_end_and_a_release_works_with_no_ended_session(
    starts_session,
):
    """No session of it ever ended: only the supervisor's record says that a run did."""
    g = _claimed()
    g.beat("lane", "L", NOW - 900)
    g.release("lane", "L", NOW - 640)
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    assert _lane(g).state == S.STOPPED_ENDED
    if starts_session:
        g.session("lane", "s2", NOW - 400)
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    lane = _lane(g)
    assert lane.state == S.WORKING and lane.item == "L" and lane.ready == ()
    assert "ddflow claim L" in lane.detail


def test_a_lane_that_gave_its_item_back_and_goes_on_is_free():
    """Nothing of it ever ended, so it was not cut off from the item: it is done with it."""
    g = _claimed()
    g.release("lane", "L", NOW - 600)
    g.add("session.prompt", "s1", "lane", NOW - 300, text="what else?")
    lane = _lane(g)
    assert lane.state in S.FREE and "works on" not in lane.detail


LATE = ["ci.result", "job.ended", "gate.out_of_order", "bug.run_passed", "worktree.removed"]


@pytest.mark.parametrize("kind", LATE)
@pytest.mark.parametrize("later", [0, 2 * HOUR])
def test_what_a_run_writes_when_it_finishes_is_no_new_run(kind, later):
    """It was started before the end, and went on without anybody: now and once it is stale."""
    g = _claimed()
    g.release("lane", "L", NOW - 640)
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    g.add(kind, "L", "lane", NOW - 300, gate="ci", sha="abc", status="passed", path="p")
    lane = _lane(g, NOW + later)
    assert lane.state == (S.GONE if later else S.STOPPED_ENDED)
    assert lane.detail == "its recorded run ended"

    g = _claimed(ended=NOW - 600)
    g.beat("lane", "L", NOW - 700)
    g.add(kind, "L", "lane", NOW - 300, gate="ci", sha="abc", status="passed", path="p")
    assert _lane(g).state == S.STOPPED_ENDED


@pytest.mark.parametrize("end", [None, EN.UNCHECKED, EN.OK])
def test_an_end_that_could_not_be_read_is_no_end(end):
    """It says nothing, so the lane is what it would be without it: free, for it gave back L."""
    g = _claimed()
    g.release("lane", "L", NOW - 640)
    if end:
        g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": end})
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    state = _lane(g).state
    assert state == S.WORKING if end == EN.OK else state in S.FREE


@pytest.mark.parametrize("ended_before", [False, True])
def test_a_lane_that_gave_its_item_back_itself_is_free(ended_before):
    """Also when an earlier run of it was recorded as ended: the release is the newest word."""
    g = _claimed()
    g.beat("lane", "L", NOW - 900)
    if ended_before:
        end = {"class": EN.OK}
        g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **end)
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    g.release("lane", "L", NOW - 200)
    assert _lane(g).state in S.FREE


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("since", ["before the end", "after the end"])
def test_a_process_started_after_a_recorded_end_is_another_run(held, since):
    """A review or a `ci run` writes no event when it starts. One the ended run left behind
    proves nothing; one that began later was started by somebody."""
    g = _claimed()
    g.beat("lane", "L", NOW - 900)
    if not held:
        g.release("lane", "L", NOW - 640)
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    began = NOW - (700 if since == "before the end" else 300)
    lane = _lane(g, probe=lambda item: began if item == "L" else 0.0)
    if since == "after the end":
        assert lane.state == S.WORKING and lane.end_class == "" and lane.remedy == ""
    else:
        assert lane.state == S.STOPPED_ENDED and lane.end_class == EN.OK


def test_the_view_asks_the_registry_since_when_a_process_runs(tmp_path):
    from ddflow.api.lane_views import _live_run
    from ddflow.core.clock import epoch
    from ddflow.services.gates import running

    since = _live_run(tmp_path)
    assert since("L") == 0 and since("") == 0
    marker = running.mark_started(tmp_path, "L", "ci")
    try:
        assert since("L") == epoch(marker.at) > 1
        assert since("M") == 0
        path = Path(marker.path)
        path.write_text(path.read_text().replace(marker.at, "no time"))
        assert since("L") > 0, "it runs, whatever its marker says about the start"
    finally:
        running.clear_started(marker)
    assert since("L") == 0


@pytest.mark.parametrize("kind", ["item.merged", "item.completed", "merge.recorded"])
def test_settling_the_item_after_a_recorded_end_is_no_new_run(kind):
    g = _claimed()
    g.beat("lane", "L", NOW - 900)
    g.add("lane.ended", "L", "supervisor", NOW - 600, lane="lane", item="L", **{"class": EN.OK})
    g.add(kind, "L", "lane", NOW - 300, sha="abc")
    assert _lane(g).state in S.STOPPED


def test_a_finished_item_is_done_not_working():
    g = _claimed(ended=NOW - 600)
    g.complete("lane", "L", NOW - 700)
    g.release("lane", "L", NOW - 650)
    assert _lane(g).state == S.STOPPED_DONE
    g.add("bug.found", "B1", "lane", NOW - 300, summary="s")
    assert _lane(g).state != S.WORKING


def test_the_advice_offers_nobody_the_item_of_a_lane_that_works():
    from ddflow.services.lanes.advise import advise

    def offers(lane):
        return [m for m in advise([lane], None, max_moves=9) if "claim L" in str(m)]

    g = _claimed()
    assert offers(_lane(g))
    g.add("gate.started", "L", "lane", NOW - 300, gate="ci")
    assert offers(_lane(g)) == [], "a second agent in the same worktree is what this is about"
