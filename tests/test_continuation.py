"""P-agent-parity.continuation (Claude part): ddflow decides stop or continue when an agent stops.

Decision D-continue-default-plain-auto-2026-11-27: the default mode is `auto`, which also picks the
next ready item; the limits (a quota pause, an ask of the agent's waiting for the operator,
`max_consecutive`, the harness's loop guard) stop it; `ask` / `off` per project, per harness and per
session (the operator says the off phrase). The pure decision is pinned case by case; the Claude
emitter (a Stop hook printing `{"decision": "block", "reason": ...}`) is driven through the real CLI
entry point the installed hook calls, as a fake harness would: it keeps going until the queue is
empty, stops at the cap and at its loop guard, and never loops.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.core import continuation as C
from ddflow.services import harnessreg as HR

AGENT = "lane-c"


# --- the pure decision -------------------------------------------------------------------------


def _inp(**kw) -> C.Inputs:
    return C.Inputs(**{"mode": "auto", "ready": ("X-1",), **kw})


@pytest.mark.parametrize(
    ("kw", "action", "why"),
    [
        ({}, C.CONTINUE, "X-1 is ready"),
        ({"held": ("H-1",)}, C.CONTINUE, "H-1 is still yours"),
        ({"ready": ()}, C.STOP, "nothing ready"),
        ({"mode": "off"}, C.STOP, "continuation is off"),
        ({"mode": "ask"}, C.NOTE, "X-1 is ready"),
        ({"mode": "bogus"}, C.STOP, "unknown continuation mode"),
        ({"quota_pause": "5h at 97%"}, C.STOP, "quota pause: 5h at 97%"),
        ({"waiting": ("Q1",)}, C.STOP, "waiting on the operator: Q1"),
        ({"loop_guard_active": True}, C.STOP, "loop guard"),
        ({"loop_guard_active": True, "loop_guard": "count"}, C.CONTINUE, "X-1 is ready"),
        ({"consecutive": 10, "max_consecutive": 10}, C.STOP, "continuation.max_consecutive"),
        ({"consecutive": 99, "max_consecutive": 0}, C.CONTINUE, "X-1 is ready"),
        (
            {"loop_guard_active": True, "loop_guard": "count", "max_consecutive": 0},
            C.STOP,
            "loop guard",
        ),
    ],
)
def test_the_decision(kw, action, why):
    d = C.decide(_inp(**kw))
    assert d.action == action and why in d.reason, d


def test_every_prompt_names_the_one_step_off_switches():
    d = C.decide(_inp(off_phrase="stop pushing"))
    assert "say `stop pushing`" in d.prompt and "continuation.mode off" in d.prompt
    assert "session decline" in d.prompt
    assert "ddflow claim X-1" in d.prompt


def test_the_held_item_comes_before_ready_work():
    d = C.decide(_inp(held=("H-1",), ready=("X-1",)))
    assert "Continue H-1" in d.prompt and "X-1" not in d.prompt.split("(")[0]


def test_the_defaults_are_plain_auto_with_the_limits_on():
    c = Config().continuation
    assert c.mode == "auto" and c.loop_guard == "honor" and c.max_consecutive > 0
    assert c.check_quota and c.session_off_phrase and c.harness_modes == {}


def test_the_claude_descriptor_records_its_mechanism_and_loop_guard_with_their_sources():
    h = HR.get("claude")
    assert h.continuation.mechanism == "stop-hook-block"
    assert h.continuation.loop_guard == "stop_hook_active"
    for key in ("continuation.mechanism", "continuation.loop_guard"):
        assert h.facts[key]["s"] in ("verified", "documented", "unverified"), h.facts[key]


# --- the Claude emitter, through the hook entry point ----------------------------------------------


def _hook(repo: Path, event: str, payload: dict, harness: str = "claude") -> tuple[int, str, str]:
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", AGENT, "hooks", "run",
         event, "--harness", harness],
        input=json.dumps(payload), capture_output=True, text=True, cwd=repo, timeout=300,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


def _stop(repo: Path, sid: str = "s-1", active: bool = False, harness: str = "claude") -> dict:
    code, out, err = _hook(repo, "stop", {"session_id": sid, "stop_hook_active": active}, harness)
    assert code == 0, err
    return json.loads(out) if out.strip().startswith("{") else {}


def _prompt(repo: Path, text: str, sid: str = "s-1") -> str:
    code, out, err = _hook(repo, "prompt", {"session_id": sid, "prompt": text})
    assert code == 0, err
    return out


def _set(repo: Path, key: str, value: str) -> None:
    code, out, err = run_cli(repo, "config", key, value, "--local")
    assert code == 0, out + err


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))  # never the operator's quotas
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    return repo


def test_a_stop_with_ready_work_blocks_with_the_next_step_and_the_off_switch(proj):
    got = _stop(proj)
    assert got.get("decision") == "block", got
    assert "ddflow --agent lane-c claim X-1" in got["reason"] and "continue off" in got["reason"]


def test_a_held_item_is_named_first(proj):
    code, out, err = run_cli(proj, "claim", "X-1", agent=AGENT)
    assert code == 0, out + err
    assert "Continue X-1" in _stop(proj)["reason"]


def test_the_loop_guard_is_honored_by_default_and_can_be_counted(proj):
    assert _stop(proj, active=True) == {}  # already in a forced continuation: let it stop
    _set(proj, "continuation.loop_guard", "count")
    assert _stop(proj, active=True).get("decision") == "block"


def test_the_cap_stops_it_and_an_operator_prompt_resets_the_count(proj):
    _set(proj, "continuation.max_consecutive", "2")
    _set(proj, "continuation.max_reoffers", "0")  # the cap alone is under test, not parking
    assert _stop(proj).get("decision") == "block"
    assert _stop(proj).get("decision") == "block"
    assert _stop(proj) == {}  # two in a row: the third stop is let through, never a loop
    _prompt(proj, "carry on please")
    assert _stop(proj).get("decision") == "block"


def test_the_session_off_phrase_turns_it_off_for_that_session_only(proj):
    out = _prompt(proj, "continue off", sid="s-1")
    assert "continuation off" in out
    assert _stop(proj, sid="s-1") == {}
    assert _stop(proj, sid="s-2").get("decision") == "block"  # another session keeps the default
    _prompt(proj, "continue on", sid="s-1")
    assert _stop(proj, sid="s-1").get("decision") == "block"


def test_a_stop_without_a_session_id_is_never_continued(proj, monkeypatch):
    # conftest's value is one an agent's command drops with a warning (`approvals.env_guard`)
    monkeypatch.delenv("DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER", raising=False)
    code, out, err = _hook(proj, "stop", {"stop_hook_active": False})
    # the hook contract for a stop with nothing to attribute it to is silence on both streams
    # (tests/test_hook_core.py::test_events_without_a_handler_yet_are_accepted_and_silent)
    assert (code, out, err) == (0, "", ""), (out, err)


def test_the_session_phrases_ignore_trailing_punctuation_on_both_sides(proj):
    _set(proj, "continuation.session_off_phrase", "halt now.")
    assert "continuation off" in _prompt(proj, "Halt now!")
    assert _stop(proj) == {}


def test_the_session_on_note_names_the_mode_that_now_applies(proj):
    _set(proj, "continuation.harness_modes", '{"claude": "ask"}')
    _prompt(proj, "continue off")
    assert "mode ask" in _prompt(proj, "continue on")


def test_off_and_ask_per_project_and_per_harness(proj):
    _set(proj, "continuation.harness_modes", '{"claude": "ask"}')
    _code, out, err = _hook(proj, "stop", {"session_id": "s-1"})
    assert out.strip() == "" and "next step" in err  # ask: suggested on stderr, nothing forced
    _set(proj, "continuation.harness_modes", "{}")
    _set(proj, "continuation.mode", "off")
    assert _stop(proj) == {}


def test_an_empty_queue_lets_the_agent_stop(proj):
    run_cli(proj, "remove", "X-1")
    assert _stop(proj) == {}


def test_a_pending_ask_of_the_agent_stops_it(proj):
    code, out, err = run_cli(
        proj, "approvals", "request", "config.set", "--target", "continuation.mode", "--reason", "t",
        agent=AGENT,
    )  # fmt: skip
    assert code == 0, out + err
    assert _stop(proj) == {}


def test_a_harness_without_a_continuation_mechanism_is_never_blocked(proj):
    tabnine = HR.get("tabnine")
    assert tabnine.continuation is None or tabnine.continuation.mechanism != "stop-hook-block"
    code, out, _err = _hook(proj, "stop", {"session_id": "s-1"}, harness="tabnine")
    assert code == 0 and "decision" not in out


def test_the_most_urgent_held_item_is_named(proj):
    run_cli(
        proj, "task", "add", "A-1", "--title", "low", "--globs", "src/a/*.py", "--priority", "200"
    )
    run_cli(
        proj, "task", "add", "Z-1", "--title", "urgent", "--globs", "src/z/*.py", "--priority", "5"
    )
    for item in ("A-1", "Z-1"):
        code, out, err = run_cli(proj, "claim", item, agent=AGENT)
        assert code == 0, out + err
    assert "Continue Z-1" in _stop(proj)["reason"]


def test_an_unreadable_session_cache_reads_as_off_until_the_on_phrase(proj):
    from ddflow.services import continuation as CS

    path = proj / CS.STATE_DIR / "h-s-1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    _code, out, err = _hook(proj, "stop", {"session_id": "s-1"})
    assert out.strip() == "" and "could not be read" in err and "continue on" in err, err
    _prompt(proj, "continue on")
    assert _stop(proj).get("decision") == "block"


def test_the_off_phrase_holds_even_when_prompt_capture_fails(proj, monkeypatch):
    import importlib

    H = importlib.import_module("ddflow.api.setup.hooks")

    def broken(*_a, **_k):
        raise OSError("capture failed")

    with monkeypatch.context() as m:  # only this patch is undone, never the fixture's env
        m.setattr(H, "_prompt_core", broken)
        payload = json.dumps({"session_id": "s-1", "prompt": "continue off"})
        H._run_hook(proj, "prompt", "claude", AGENT, payload)
    assert _stop(proj) == {}


def test_a_quota_store_that_cannot_be_read_stops_it_and_an_absent_one_does_not(proj, tmp_path):
    assert _stop(proj).get("decision") == "block"  # no quotas.json at all: nothing declared
    store = tmp_path / "xdg" / "ddflow" / "quotas.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{broken")
    code, out, err = _hook(proj, "stop", {"session_id": "s-2"})
    assert code == 0 and out.strip() == "", out
    assert "not continued" in err and "quota could not be read" in err, err
    store.unlink()  # repaired (here: removed): continuation comes back
    assert _stop(proj, sid="s-2").get("decision") == "block"


def test_an_expired_lease_is_not_held_work(proj):
    _set(proj, "lease.ttl_s", "60")
    _set(proj, "lease.grace_s", "0")
    run_cli(
        proj, "task", "add", "E-1", "--title", "old", "--globs", "src/e/*.py", "--priority", "1"
    )
    code, out, err = run_cli(proj, "claim", "E-1", agent=AGENT)
    assert code == 0, out + err
    from ddflow.infra.log import EventLog

    EventLog(proj, "reaper").append("lease.expired", "E-1", {"holder": AGENT, "at": 1.0})
    reason = _stop(proj)["reason"]
    assert "Continue E-1" not in reason and "X-1" in reason, reason


def test_colliding_session_phrases_are_named_not_silently_broken(proj):
    _set(proj, "continuation.session_on_phrase", "Continue off!")
    out = _prompt(proj, "continue off")
    assert "continuation off" in out and "reads the same" in out  # the off switch still works
    assert _stop(proj) == {}


def test_the_installed_claude_stop_hook_is_synchronous(proj):
    """Its block reply must reach Claude before it stops: an `async` hook is fire-and-forget."""
    from ddflow.services import claudehooks as CH

    spec = CH.spec("claude", "stop")
    assert spec.blocking and not spec.background
    settings = proj / ".claude" / "settings.json"
    CH.install_spec(proj, spec)
    data = json.loads(settings.read_text())
    data["hooks"]["Stop"][0]["hooks"][0]["async"] = True  # as an older ddflow installed it
    settings.write_text(json.dumps(data))
    assert CH.drift_state(proj, spec) == "older"  # doctor and the brief name it for a refresh
    assert "updated" in CH.install_spec(proj, spec)
    entries = [h for g in json.loads(settings.read_text())["hooks"]["Stop"] for h in g["hooks"]]
    assert len(entries) == 1 and "async" not in entries[0], entries


def test_the_legacy_prompt_alias_also_switches_continuation_off(proj):
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(proj), "--agent", AGENT, "hooks", "prompt"],
        input=json.dumps({"session_id": "s-1", "prompt": "continue off"}),
        capture_output=True, text=True, cwd=proj, timeout=300,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    assert _stop(proj) == {}


def test_a_second_session_of_the_same_agent_is_not_told_to_continue_the_first_ones_item(proj):
    code, out, err = run_cli(proj, "claim", "X-1", agent=AGENT)
    assert code == 0, out + err
    _prompt(proj, "work on X-1", sid="s-live")  # the session that holds X-1 is open
    _prompt(proj, "hello", sid="s-other")
    got = _stop(proj, sid="s-other")
    assert "X-1" not in json.dumps(got), got  # X-1 is not ready (held) and not offered as held


# --- an offer the session does not take is parked (B0907ca5961) ---------------------------------


def test_the_decision_names_the_item_it_offers():
    assert C.decide(_inp()).item == "X-1"
    assert C.decide(_inp(held=("H-1",))).item == ""  # held work is the session's own, not an offer
    assert C.decide(_inp(ready=())).item == ""


def test_an_offer_the_session_never_takes_is_parked_and_survives_the_operator_speaking(proj):
    run_cli(
        proj, "task", "add", "Y-1", "--title", "more", "--globs", "src/y/*.py", "--priority", "500"
    )
    assert "claim X-1" in _stop(proj)["reason"]
    assert "claim X-1" in _stop(proj)["reason"]  # offered twice: continuation.max_reoffers
    _prompt(proj, "hello")  # the operator's prompt resets the count, not the parked offer
    third = _stop(proj)
    assert "X-1" not in json.dumps(third), third  # parked: the next ready item is offered instead
    assert "claim Y-1" in third["reason"]


def test_when_every_ready_item_is_parked_the_agent_may_stop_and_the_operator_is_told(proj):
    _stop(proj)
    _stop(proj)
    code, out, err = _hook(proj, "stop", {"session_id": "s-1"})
    assert code == 0 and out.strip() == "", out
    assert "X-1" in err and "parked" in err and "continue on" in err, err


def test_parking_can_be_turned_off_and_the_on_phrase_clears_it(proj):
    _stop(proj)
    _stop(proj)
    assert _stop(proj) == {}
    _prompt(proj, "continue off")
    _prompt(proj, "continue on")  # the operator asks for continuation again
    assert "claim X-1" in _stop(proj)["reason"]
    _set(proj, "continuation.max_reoffers", "0")
    for _ in range(4):
        assert "claim X-1" in _stop(proj, sid="s-2")["reason"]


def test_a_parked_item_is_offered_again_once_it_has_left_and_returned_to_the_ready_set(proj):
    _stop(proj)
    _stop(proj)
    assert _stop(proj) == {}
    code, out, err = run_cli(proj, "claim", "X-1", agent=AGENT)  # the session takes it after all
    assert code == 0, out + err
    assert "Continue X-1" in _stop(proj)["reason"]  # held, so no longer ready: the park is dropped
    code, out, err = run_cli(proj, "release", "X-1", "--note", "t", agent=AGENT)
    assert code == 0, out + err
    assert "claim X-1" in _stop(proj)["reason"]  # ready again: a fresh offer


def test_an_item_overlapping_a_live_lease_of_another_agent_is_not_offered(proj):
    run_cli(
        proj, "task", "add", "P-1", "--title", "parent", "--globs", "src/x/*.py", "--priority", "1"
    )
    code, out, err = run_cli(proj, "claim", "P-1", agent="someone-else")
    assert code == 0, out + err
    run_cli(proj, "task", "add", "F-1", "--title", "follow-up", "--globs", "src/x/sub/*.py")
    reason = json.dumps(_stop(proj))
    assert "F-1" not in reason and "X-1" not in reason, reason


def test_a_park_outlives_a_spell_of_the_item_not_being_ready(proj):
    _stop(proj)
    _stop(proj)
    assert _stop(proj) == {}  # parked
    code, out, err = run_cli(proj, "claim", "X-1", agent="someone-else")  # not ready for a while
    assert code == 0, out + err
    assert _stop(proj) == {}
    code, out, err = run_cli(proj, "release", "X-1", "--note", "t", agent="someone-else")
    assert code == 0, out + err
    assert _stop(proj) == {}  # ready again, still parked: the budget did not renew


def test_a_follow_up_of_an_unmerged_item_is_not_offered(proj):
    run_cli(proj, "remove", "X-1")
    run_cli(proj, "task", "add", "P-2", "--title", "parent", "--globs", "src/z/*.py")
    code, out, err = run_cli(proj, "claim", "P-2", agent="someone-else")
    assert code == 0, out + err
    code, out, err = run_cli(
        proj,
        "task",
        "add",
        "F-2",
        "--title",
        "follow-up",
        "--needs",
        "P-2",
        "--globs",
        "src/f/*.py",
    )
    assert code == 0, out + err
    assert _stop(proj) == {}


def test_a_ready_offer_keeps_the_calling_lanes_identity(proj):
    """B-subagent-lane-uses-control-identity: a resumed lane is not renamed to the control tree."""
    assert "ddflow --agent lane-c claim X-1" in _stop(proj)["reason"]


def test_an_unnamed_stop_offers_the_plain_claim_without_a_lane_name(proj):
    """The hook default (tree-derived) identity is no lane's own name: the offer must not repeat it."""
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(proj), "hooks", "run", "stop",
         "--harness", "claude"],
        input=json.dumps({"session_id": "s-u", "stop_hook_active": False}),
        capture_output=True, text=True, cwd=proj, timeout=300,
        env={**{k: v for k, v in os.environ.items() if k != "DDFLOW_AGENT"},
             "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    reason = json.loads(p.stdout)["reason"]
    assert "`ddflow claim X-1`" in reason and "--agent" not in reason, reason


# --- Bbaff62ba06: a recorded decline, and harness-reported background subagents -----------------


def test_a_recorded_decline_stops_the_ready_offer_and_names_who_lifts_it():
    d = C.decide(_inp(declined="research only"))
    assert d.action == C.STOP and "declined" in d.reason and "research only" in d.reason
    # both resumers are named: the operator's next prompt and the agent's own next claim
    assert "operator's next prompt" in d.reason and "next claim" in d.reason


def test_a_decline_never_stops_work_the_agent_already_holds_nor_a_lane():
    assert C.decide(_inp(declined="x", held=("H-1",))).action == C.CONTINUE
    assert C.decide(_inp(declined="x", scope="L-1", held=("L-1",))).action == C.CONTINUE
    # a lane that holds nothing is stopped by its own rule, not by the decline
    lane = C.decide(_inp(declined="x", scope="L-1"))
    assert lane.action == C.STOP and "declined" not in lane.reason


def test_the_background_wait_is_bounded_and_yields_to_the_parked_reason():
    assert C.decide(_inp(background=1, waited=9, max_waits=10)).action == C.STOP
    assert C.decide(_inp(background=1, waited=10, max_waits=10)).action == C.CONTINUE
    # the bound is its own knob, independent of max_consecutive (even 0)
    assert C.decide(_inp(background=1, waited=2, max_waits=3, max_consecutive=0)).waiting
    assert C.decide(_inp(background=1, waited=3, max_waits=3, max_consecutive=0)).forced
    d = C.decide(_inp(background=1, ready=(), parked=("X-1",)))
    assert "parked" in d.reason and not d.waiting
    assert C.decide(_inp(background=2)).waiting


def test_a_decline_ends_at_a_later_prompt_or_a_later_lease():
    from ddflow.core.events import Event
    from ddflow.services import continuation as CS

    def note(ts, who="a"):
        return Event(
            "session.note",
            "s",
            {"text": CS.decline_text("why"), "source": CS.DECLINE_SOURCE},
            who,
            ts=ts,
        )

    old, new = "2026-12-09T10:00:00.000000Z", "2026-12-09T11:00:00.000000Z"
    assert CS.declined([note(new)], "a", old) == "why"
    assert CS.declined([note(old)], "a", new) == ""  # the operator spoke after it
    assert CS.declined([note(new, "b")], "a") == ""  # another agent's
    lease = Event("lease.acquired", "X-1", {}, "a", ts=new)
    assert CS.declined([note(old), lease], "a") == ""  # the agent took an item since
    assert CS.declined([lease, note(new)], "a") == "why"  # a decline after the claim holds


def test_running_background_subagents_make_an_unscoped_idle_session_wait():
    d = C.decide(_inp(background=3))
    assert d.action == C.STOP and d.waiting and "3 background" in d.reason
    assert C.decide(_inp(background=3, held=("H-1",))).action == C.CONTINUE
    assert C.decide(_inp(background=0)).action == C.CONTINUE  # undeclared or none running
    lane = C.decide(_inp(background=3, scope="L-1", held=("L-1",)))
    assert lane.action == C.CONTINUE and not lane.waiting  # a lane keeps its own latch
    idle_lane = C.decide(_inp(background=3, scope="L-1"))  # a lane holding nothing: not a wait
    assert not idle_lane.waiting and "not held by this lane" in idle_lane.reason


def test_the_off_hint_names_only_commands_that_exist():
    prompt = C.decide(_inp()).prompt
    assert 'ddflow session decline "<why>"' in prompt
    assert "approvals request" not in prompt


def test_the_background_count_reads_a_count_a_list_or_nothing():
    from ddflow.api.setup import hooks_continuation as HC

    assert HC.background_count({"bg": 2}, "bg") == 2
    assert HC.background_count({"bg": 2.0}, "bg") == 2  # a count a serializer wrote as a float
    assert HC.background_count({"bg": ["a", "b", "c"]}, "bg") == 3
    assert HC.background_count({"bg": {"a": 1}}, "bg") == 1
    assert HC.background_count({"bg": True}, "bg") == 1
    assert HC.background_count({"bg": "many"}, "bg") == 0
    assert HC.background_count({"bg": -4}, "bg") == 0
    assert HC.background_count({"bg": 2}, "") == 0  # a harness that declares none is unaffected
    assert HC.background_count({}, "bg") == 0


def test_a_decline_with_a_reason_silences_the_stop_hook_until_the_operator_speaks(proj):
    assert "claim X-1" in _stop(proj)["reason"]
    code, out, err = run_cli(
        proj, "session", "decline", "operator asked for research only", agent=AGENT
    )
    assert code == 0, out + err
    assert _stop(proj) == {}
    assert _stop(proj) == {}  # held for every later stop, not once
    _prompt(proj, "ok, go ahead")  # the operator speaks: the decline is spent
    assert "claim X-1" in _stop(proj)["reason"]


def test_a_decline_needs_a_reason(proj):
    code, _out, _err = run_cli(proj, "session", "decline", "  ", agent=AGENT)
    assert code != 0
    assert "claim X-1" in _stop(proj)["reason"]


def test_another_agents_decline_is_not_this_ones(proj):
    code, out, err = run_cli(proj, "session", "decline", "no", agent="someone-else")
    assert code == 0, out + err
    assert "claim X-1" in _stop(proj)["reason"]


def test_taking_an_item_after_a_decline_lifts_it(proj):
    _prompt(proj, "research only")  # the operator's prompt opens the session the decline joins
    run_cli(proj, "session", "decline", "no", agent=AGENT)
    assert _stop(proj) == {}
    code, out, err = run_cli(proj, "claim", "X-1", agent=AGENT)
    assert code == 0, out + err
    assert "Continue X-1" in _stop(proj)["reason"]
    # give the item back with no operator prompt in between: the claim ended the decline, so the
    # ready offer resumes (a decline that only an operator prompt lifted would still hold)
    code, out, err = run_cli(proj, "pause", "X-1", "--note", "back", agent=AGENT)
    assert code == 0, out + err
    assert "ddflow --agent lane-c claim X-1" in _stop(proj).get("reason", "")


def test_the_descriptor_background_field_needs_a_mechanism_and_defaults_to_none():
    from ddflow.services import harnessv2 as H2

    assert H2.Continuation().background_field == ""  # a harness that declares none is unaffected
    with pytest.raises(H2.DescriptorError, match="background_field"):
        H2._validate_continuation(H2.Continuation(background_field="bg"), "t.toml")
    H2._validate_continuation(
        H2.Continuation(mechanism="stop-hook-block", background_field="bg"), "t.toml"
    )


def test_the_wait_budget_is_per_episode_it_renews_once_no_subagent_runs(tmp_path):
    from ddflow.core.model import State
    from ddflow.services import continuation as CS

    repo, cfg = tmp_path, Config.load(tmp_path)
    CS.save_state(repo, "s", CS.SessionState(waited=7))
    kw = {"agent": "a", "sid": "s", "harness": "claude", "loop_guard_active": False}
    inp, _ = CS.gather(repo, cfg, State(), background=2, **kw)
    assert inp.waited == 7  # still the same episode: the count carries
    inp, _ = CS.gather(repo, cfg, State(), background=0, **kw)
    assert inp.waited == 0 and CS.load_state(repo, "s").waited == 0


def test_the_decline_is_an_mcp_route_of_the_note_tool_and_records_the_same_decline(proj):
    from ddflow.services import continuation as CS
    from ddflow.services import identity as ID
    from ddflow.surfaces.mcp import Server

    srv = Server(proj)

    def call(name: str, args: dict) -> dict:
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {**args, "as_agent": AGENT}},
        }
        return srv.handle(msg)["result"]

    log0, _who0 = ID.open_log(proj, Config.load(proj), AGENT)
    before = len(log0.read_all())
    blank = call("ddflow_session_note", {"decline": True, "text": "  "})
    assert blank.get("isError"), blank  # a reason is required over MCP too
    after = len(ID.open_log(proj, Config.load(proj), AGENT)[0].read_all())
    assert after == before, "a rejected decline appended an event"
    assert _stop(proj)["decision"] == "block"  # nothing was recorded
    for name, args in (
        ("ddflow_session_note", {"decline": True, "text": "via the note tool"}),
        ("ddflow_session", {"action": "note", "decline": True, "text": "via the family tool"}),
    ):
        assert not call(name, args).get("isError")
        log, _who = ID.open_log(proj, Config.load(proj), AGENT)
        reasons = [CS.declined([e], AGENT) for e in log.read_all() if e.agent == AGENT]
        assert [r for r in reasons if r][-1] == args["text"], (name, reasons)
        assert _stop(proj) == {}  # the Stop hook reads it as the CLI route's decline


def test_max_waits_is_a_validated_positive_knob_with_default_ten(proj):
    from ddflow.config_sections.continuation import ContinuationConfig as CC

    assert CC().max_waits == 10
    for bad in ("0", "-1", "many"):
        code, out, err = run_cli(proj, "config", "continuation.max_waits", bad, "--local")
        assert code != 0, (bad, out + err)  # a non-positive or non-integer bound is refused
    _set(proj, "continuation.max_waits", "3")
    assert Config.load(proj).continuation.max_waits == 3  # an operator value is read
