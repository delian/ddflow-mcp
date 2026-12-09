"""B15de17e5f4: a managed lane is scoped to its one item; a recorded blocker ends the offers.

A lane ddflow launched (its `lane.launched` audit note names the agent and item) is never offered
other ready items by the continuation; once its item has a recorded blocker (a pause, a block, a
park) or is finished it gets ONE final "stop and report" message and then nothing. A session with
no launch record (a user-run agent, HYB-coresident-user-agent) keeps the plain behaviour.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_continuation import (  # noqa: F401
    AGENT,
    _hook,
    _stop,
    proj,
)

from ddflow.config import Config
from ddflow.core import continuation as C
from ddflow.core.events import Event
from ddflow.services import continuation as CS


def _launch(repo: Path, item: str, agent: str = AGENT) -> None:
    from ddflow.infra.log import EventLog

    EventLog(repo, "control").append(
        "session.note",
        item,
        {
            "text": "lane.launched " + json.dumps({"agent": agent, "template": "t"}),
            "item": item,
            "source": "lane-launch",
        },
    )


def _pause(repo: Path, item: str, agent: str = AGENT) -> None:
    from ddflow.infra.log import EventLog

    EventLog(repo, agent).append(
        "item.paused", item, {"holder": agent, "note": "blocked: cannot reach the worktree"}
    )


# --- the pure decision ---------------------------------------------------------------------------


def test_a_scoped_lane_is_never_offered_ready_work():
    d = C.decide(C.Inputs(mode="auto", scope="X-1", ready=("Y-1",)))
    assert d.action == C.STOP and "Y-1" not in d.prompt


def test_a_scoped_lane_with_a_blocker_gets_one_final_message_then_none():
    first = C.decide(C.Inputs(mode="auto", scope="X-1", blocked="paused", ready=("Y-1",)))
    assert first.action == C.CONTINUE and first.final and "Y-1" not in first.prompt
    assert "stop" in first.prompt.lower() and "X-1" in first.prompt
    again = C.decide(
        C.Inputs(mode="auto", scope="X-1", blocked="paused", final_sent=True, ready=("Y-1",))
    )
    assert again.action == C.STOP and "blocker" in again.reason


def test_a_scoped_lane_still_continues_its_own_held_item():
    d = C.decide(C.Inputs(mode="auto", scope="X-1", held=("X-1",), ready=("Y-1",)))
    assert d.action == C.CONTINUE and "Continue X-1" in d.prompt


# --- through the hook --------------------------------------------------------------------------


def test_the_lane_is_found_from_its_launch_record(proj):  # noqa: F811
    _launch(proj, "X-1")
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    events = EventLog(proj, "r").read_all()
    assert CS.lane_scope(events, AGENT) == ("X-1", "")
    assert CS.lane_scope(events, "someone-else") == ("", "")
    _pause(proj, "X-1")
    assert CS.lane_scope(EventLog(proj, "r").read_all(), AGENT) == ("X-1", "paused")
    assert fold(events, strict=False) is not None


def test_a_lane_with_a_recorded_blocker_is_not_reprompted_with_other_items(proj):  # noqa: F811
    from _cli_helpers import run_cli

    run_cli(proj, "task", "add", "Y-1", "--title", "more", "--globs", "src/y/*.py")
    run_cli(proj, "task", "add", "Z-1", "--title", "more", "--globs", "src/z/*.py")
    _launch(proj, "X-1")
    _pause(proj, "X-1")
    seen = []
    for _ in range(6):
        seen.append(_stop(proj))
    blob = json.dumps(seen)
    assert "Y-1" not in blob and "Z-1" not in blob and "claim X-1" not in blob, seen
    finals = [s for s in seen if s.get("decision") == "block"]
    assert len(finals) == 1, seen  # exactly one final stop-and-report message


def test_a_user_run_session_without_a_launch_record_keeps_offering(proj):  # noqa: F811
    first = _stop(proj)
    assert first.get("decision") == "block" and "claim X-1" in first["reason"]


@pytest.mark.parametrize("writer", ["b", "unrelated-worker"])
def test_event_helper_ignores_other_agents_blockers(writer):
    evs = [
        Event(
            "session.note", "X-1", {"text": 'lane.launched {"agent": "a"}', "source": "lane-launch"}
        ),
        Event("item.paused", "X-1", {"holder": "b"}, agent=writer),
    ]
    assert CS.lane_scope(evs, "a") == ("X-1", "")


def test_event_helper_lane_authorship_overrides_other_holder():
    evs = [
        Event(
            "session.note", "X-1", {"text": 'lane.launched {"agent": "a"}', "source": "lane-launch"}
        ),
        Event("item.blocked", "X-1", {"holder": "b"}, agent="a"),
    ]
    assert CS.lane_scope(evs, "a") == ("X-1", "blocked")


@pytest.mark.parametrize("writer", ["a", "controller", "operator", "unrelated-worker"])
@pytest.mark.parametrize(
    ("kind", "word"),
    [("item.paused", "paused"), ("item.blocked", "blocked"), ("lane.parked", "parked")],
)
def test_holderless_blocker_from_any_writer_is_accepted_queue_state(kind, word, writer):
    """B-continuation-latch-authorship-unchecked: the accepted rule keeps a blocker terminal."""
    evs = [
        Event(
            "session.note", "X-1", {"text": 'lane.launched {"agent": "a"}', "source": "lane-launch"}
        ),
        Event(kind, "X-1", {}, agent=writer),
    ]
    scope, blocked = CS.lane_scope(evs, "a")
    assert (scope, blocked) == ("X-1", word)
    decision = C.decide(C.Inputs(mode="auto", scope=scope, held=(scope,), blocked=blocked))
    assert (
        decision.final and "Stop now" in decision.prompt and "Continue X-1" not in decision.prompt
    )


pytestmark = pytest.mark.filterwarnings("ignore")


def test_the_on_phrase_clears_the_final_message_latch(tmp_path):
    CS.save_state(tmp_path, "s", CS.SessionState(final=True))
    CS.on_prompt(tmp_path, Config(), "s", "continue on")
    assert CS.load_state(tmp_path, "s").final is False


@pytest.mark.parametrize("blocked", ["", "paused"])
def test_the_off_switch_stops_a_scoped_lane_too(blocked):
    d = C.decide(C.Inputs(mode="off", scope="X-1", held=("X-1",), blocked=blocked))
    assert d.action == C.STOP and "off" in d.reason


def test_a_scoped_lane_whose_item_ended_stops_without_a_final_message():
    d = C.decide(C.Inputs(mode="auto", scope="X-1", blocked="completed", ready=("Y-1",)))
    assert d.action == C.STOP and not d.final


def test_ask_mode_only_suggests_the_final_message():
    d = C.decide(C.Inputs(mode="ask", scope="X-1", blocked="paused"))
    assert d.action == C.NOTE and not d.forced and not d.final


def test_a_blocker_of_another_item_does_not_block_this_lane():
    evs = [
        Event(
            "session.note", "X-1", {"text": 'lane.launched {"agent": "a"}', "source": "lane-launch"}
        ),
        Event("item.blocked", "Y-9", {"reason": "r"}, agent="a"),
    ]
    assert CS.lane_scope(evs, "a") == ("X-1", "")


def test_lane_scope_maps_each_record_to_its_word_and_the_decision_acts_on_it():
    #: record kind -> (word, action, final message?): stated here, not read from production
    want = {
        "item.paused": ("paused", C.CONTINUE, True),
        "item.blocked": ("blocked", C.CONTINUE, True),
        "lane.parked": ("parked", C.CONTINUE, True),
        "item.completed": ("completed", C.STOP, False),
        "item.abandoned": ("abandoned", C.STOP, False),
    }
    launch = Event(
        "session.note", "X-1", {"text": 'lane.launched {"agent": "a"}', "source": "lane-launch"}
    )
    for kind, (word, action, final) in want.items():
        scope, blocked = CS.lane_scope([launch, Event(kind, "X-1", {}, agent="a")], "a")
        assert (scope, blocked) == ("X-1", word)
        d = C.decide(C.Inputs(mode="auto", scope=scope, blocked=blocked, ready=("Y-1",)))
        assert d.item == "" and "Y-1" not in d.prompt
        assert (d.action, d.final) == (action, final), (kind, d)


# --- Bd3bce6e4e2: a redacted launch note still scopes the lane ------------------------------------


def _note(agent_in_text: str, ev_agent: str = "", extra: dict | None = None) -> Event:
    body = {"agent": agent_in_text, **(extra or {})}
    return Event(
        "session.note",
        "X-1",
        {"text": "lane.launched " + json.dumps(body), "source": "lane-launch"},
        agent=ev_agent,
    )


def _paused_by(agent: str) -> Event:
    return Event("item.paused", "X-1", {"holder": agent}, agent=agent)


def test_a_redacted_launch_note_is_matched_by_the_events_own_agent():
    me = "kilo-monster3-j6v9"
    evs = [_note("kilo-[REDACTED:hostname]-j6v9", me), _paused_by(me)]
    assert CS.lane_scope(evs, me) == ("X-1", "paused")


def test_a_redacted_launch_note_is_matched_without_the_events_agent():
    me = "kilo-monster3-j6v9"
    evs = [_note("kilo-[REDACTED:hostname]-j6v9", ""), _paused_by(me)]
    assert CS.lane_scope(evs, me) == ("X-1", "paused")


def test_any_redaction_kind_in_the_note_still_matches():
    me = "lane-secret-host-j6v9"
    evs = [_note("lane-[REDACTED:secret]-[REDACTED:hostname]-j6v9", ""), _paused_by(me)]
    assert CS.lane_scope(evs, me) == ("X-1", "paused")
    # a different lane that the pattern does not fit is not scoped by it
    assert CS.lane_scope(evs, "other-agent") == ("", "")
    assert CS.lane_scope(evs, "lane-x-j6v8") == ("", "")  # the literal tail differs


def test_a_note_for_another_agent_is_not_taken_for_this_one():
    evs = [_note("a", "a")]
    assert CS.lane_scope(evs, "b") == ("", "")
    assert CS.lane_scope([_note("", "control")], "") == ("", "")


def test_a_second_blocker_gets_its_own_final_message_after_the_lane_resumes(tmp_path):
    """Weak point (a): the final latch holds for one blocker only."""
    evs = [_note("a", "a"), _paused_by("a")]
    scope, blocked = CS.lane_scope(evs, "a")
    assert (scope, blocked) == ("X-1", "paused")
    assert C.decide(C.Inputs(mode="auto", scope=scope, blocked=blocked)).final
    st = CS.SessionState(final=True, final_gen="X-1:1:0")  # one launch, no unblock yet
    CS.save_state(tmp_path, "s", st)
    # still the same blocker: the latch holds, no second message
    assert CS._unlatch(tmp_path, "s", st, evs, "a").final is True
    # resumed AND blocked again with no stop between: the count moved, so the latch is re-armed
    evs += [Event("lane.resumed", "X-1", {"by": "a"}, agent="a"), _paused_by("a")]
    st = CS._unlatch(tmp_path, "s", st, evs, "a")
    assert st.final is False and CS.load_state(tmp_path, "s").final is False
    # a user-run session (no launch note) is never touched
    keep = CS.SessionState(final=True)
    assert CS._unlatch(tmp_path, "s", keep, [], "nobody").final is True


def test_a_redacted_name_that_differs_inside_the_marker_still_matches():
    """The marker stands for any text, so a sibling lane with the same literal ends is the
    pattern's own agent (the id cannot be told apart once redacted)."""
    evs = [_note("lane-[REDACTED:secret]-j6v9", "")]
    assert CS.lane_scope(evs, "lane-whatever-j6v9")[0] == "X-1"
    assert CS.lane_scope(evs, "lane-whatever-j6v8") == ("", "")


def test_a_redacted_note_attributed_to_another_agent_never_matches_by_pattern():
    evs = [_note("kilo-[REDACTED:hostname]", "kilo-host")]
    assert CS.lane_scope(evs, "kilo-host-bug-lanes") == ("", "")
    assert CS.lane_scope(evs, "kilo-host")[0] == "X-1"


def test_a_note_naming_another_lane_in_the_clear_is_not_taken_from_the_event_agent():
    evs = [_note("bob", "alice")]  # a controller (alice) recorded bob's launch
    assert CS.lane_scope(evs, "alice") == ("", "")
    assert CS.lane_scope(evs, "bob")[0] == "X-1"
    # an unreadable body still falls back to the event's own agent
    bad = Event(
        "session.note", "X-1", {"text": "lane.launched {oops", "source": "lane-launch"}, agent="a"
    )
    assert CS.lane_scope([bad], "a")[0] == "X-1"


def test_a_second_blocker_is_reported_again_end_to_end(proj):  # noqa: F811
    from ddflow.infra.log import EventLog

    _launch(proj, "X-1")
    _pause(proj, "X-1")
    first = _stop(proj)
    assert first.get("decision") == "block" and "recorded blocker" in first["reason"]
    assert _stop(proj).get("decision") != "block"  # the one final message only
    EventLog(proj, AGENT).append("lane.resumed", "X-1", {"by": AGENT})
    _stop(proj)  # unblocked: the latch is lifted
    _pause(proj, "X-1")
    again = _stop(proj)
    assert again.get("decision") == "block" and "recorded blocker" in again["reason"], again


def test_a_controller_attributed_redacted_note_scopes_the_matching_lane():
    me = "kilo-monster3-j6v9"
    evs = [_note("kilo-[REDACTED:hostname]-j6v9", "control"), _paused_by(me)]
    assert CS.lane_scope(evs, me) == ("X-1", "paused")
    assert CS.lane_scope(evs, "someone-else") == ("", "")


def test_resume_then_a_second_blocker_before_any_stop_is_reported_again(proj):  # noqa: F811
    from ddflow.infra.log import EventLog

    _launch(proj, "X-1")
    _pause(proj, "X-1")
    assert _stop(proj).get("decision") == "block"
    EventLog(proj, AGENT).append("lane.resumed", "X-1", {"by": AGENT})
    _pause(proj, "X-1")  # no stop hook ran between the resume and this blocker
    again = _stop(proj)
    assert again.get("decision") == "block" and "recorded blocker" in again["reason"], again


def test_an_operator_prompt_keeps_the_final_latch_generation(tmp_path):
    CS.save_state(tmp_path, "s", CS.SessionState(count=2, final=True, final_gen="X-1:1:0"))
    CS.on_prompt(tmp_path, Config(), "s", "please carry on")
    got = CS.load_state(tmp_path, "s")
    assert got.final is True and got.final_gen == "X-1:1:0" and got.count == 0


def test_a_redacted_note_whose_literal_parts_contradict_the_agent_never_scopes_it():
    evs = [_note("bob-[REDACTED:hostname]", "alice")]
    assert CS.lane_scope(evs, "alice") == ("", "")  # alice only recorded it
    assert CS.lane_scope(evs, "bob-host")[0] == "X-1"
    evs = [_note("kilo-[REDACTED:hostname]-j6v9", "control")]
    assert CS.lane_scope(evs, "control") == ("", "")


def test_a_fully_redacted_note_is_read_from_the_event_agent_alone():
    evs = [_note("[REDACTED:hostname]", "lane-1")]
    assert CS.lane_scope(evs, "lane-1")[0] == "X-1"
    assert CS.lane_scope(evs, "lane-2") == ("", "")


def test_a_latch_saved_before_the_generation_existed_errs_toward_one_more_report(tmp_path):
    import json as _json

    path = CS._path(tmp_path, "s")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps({"count": 1, "mode": "", "offers": {}, "final": True}))
    me = "a"
    evs = [
        _note(me, me),
        _paused_by(me),
        Event("lane.resumed", "X-1", {"by": me}, agent=me),
        _paused_by(me),
    ]
    st = CS._unlatch(tmp_path, "s", CS.load_state(tmp_path, "s"), evs, me)
    # the second blocker is never swallowed: the lane is told once more rather than never
    assert st.final is False and st.final_gen == CS._scan(evs, me)[2]
    # and the re-armed state holds for that blocker afterwards (one report, not one per stop)
    assert CS.relatch(
        st.__class__(final=True, final_gen=st.final_gen), "paused", st.final_gen
    ).final


def test_a_relaunch_re_arms_the_final_latch(tmp_path):
    """A resumed/relaunched lane (a second launch note) that blocks again before any stop hook
    ran is told once more: the latch generation counts launches as well as unblocks."""
    evs = [_note("a", "a"), _paused_by("a")]
    st = CS.SessionState(final=True, final_gen="X-1:1:0")  # one launch, no unblock yet
    CS.save_state(tmp_path, "s", st)
    assert CS._unlatch(tmp_path, "s", st, evs, "a").final is True
    evs += [_note("a", "a"), _paused_by("a")]
    got = CS._unlatch(tmp_path, "s", st, evs, "a")
    assert got.final is False and got.final_gen == CS._scan(evs, "a")[2]


def test_a_relaunch_onto_another_item_re_arms_the_latch(tmp_path):
    def note(item):
        n = _note("a", "a")
        return Event(n.kind, item, {**n.data, "item": item}, agent="a")

    def pause(item):
        return Event("item.paused", item, {"holder": "a"}, agent="a")

    evs = [note("X-1"), pause("X-1"), Event("lane.resumed", "X-1", {"by": "a"}, agent="a")]
    evs += [pause("X-1")]
    st = CS.SessionState(final=True, final_gen=CS._scan(evs, "a")[2])
    assert CS._unlatch(tmp_path, "s", st, evs, "a").final is True
    evs += [note("Y-1"), pause("Y-1")]  # a different item whose counts could collide
    got = CS._unlatch(tmp_path, "s", st, evs, "a")
    assert got.final is False and got.final_gen == CS._scan(evs, "a")[2]
