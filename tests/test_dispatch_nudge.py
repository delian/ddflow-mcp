"""DX-dispatch-nudge: the hook hint "N slots free; start: ids", deduplicated and bounded.

Falsifiers: no hint when no slot is free or nothing is ready; one hint when a slot is free
and an item ready; the same state twice emits once; a changed state waits out the cool-down;
the hint is token-capped and never lists more than the free slots; the knob turns it off;
and a failure inside the nudge never reaches the session.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config
from ddflow.config_sections.dispatch import DispatchConfig
from ddflow.services.dispatch import nudge as N

H = importlib.import_module("ddflow.api.setup.hooks")
COOL = 1200


def _row(item: str) -> dict:
    return {"item": item, "lane": "l", "globs": [], "note": "", "brief": ""}


def _data(free: int, ids: tuple[str, ...] = (), moves: tuple = ()) -> dict:
    return {"free": free, "starts": [_row(i) for i in ids], "moves": list(moves)}


def _decide(data, state=None, now=1000.0, **kw):
    kw.setdefault("cooldown_s", COOL)
    return N.decide(data, state or {}, now, **kw)


def test_no_hint_when_no_slot_is_free():
    text, _ = _decide(_data(0, ("a",)))
    assert text == ""


def test_no_hint_when_nothing_is_ready():
    text, state = _decide(_data(3, ()))
    assert text == "" and not state.get("fp")


def test_hint_when_slot_free_and_item_ready():
    text, state = _decide(_data(2, ("a", "b")))
    assert text == "2 slots free; start: a, b"
    assert state["fp"] and state["at"] == 1000.0


def test_same_state_twice_emits_once():
    data = _data(2, ("a", "b"))
    first, st = _decide(data)
    second, _ = _decide(data, st, now=1000.0 + 10 * COOL)  # even long after the cool-down
    assert first and second == ""


def test_changed_state_waits_out_the_cooldown_then_emits():
    _, st = _decide(_data(1, ("a",)))
    early, st2 = _decide(_data(1, ("b",)), st, now=1000.0 + COOL - 1)
    late, _ = _decide(_data(1, ("b",)), st, now=1000.0 + COOL)
    assert early == "" and st2 == st  # a held hint is not recorded as shown
    assert late == "1 slot free; start: b"


def test_cap_respected_lists_no_more_than_free_slots_and_max_items():
    text, _ = _decide(_data(2, ("a", "b", "c", "d")))
    assert text == "2 slots free; start: a, b (+2 more)"
    text, _ = _decide(_data(9, tuple("abcdefgh")), max_items=3)
    assert text.endswith("start: a, b, c (+5 more)")


def test_text_is_token_capped():
    text, _ = _decide(_data(2, ("x" * 300, "y" * 300)), max_chars=80)
    assert 0 < len(text) <= 80


def test_b92_resume_action_triggers_the_hint_without_a_launch_template_start():
    """B92d56a6af6: starts=[] used to hide the only continuation the queue offered."""
    action = {
        "verb": "resume",
        "item": "paused-item",
        "owner": "controller",
        "state": "actionable",
        "deadline_at": 2000,
        "attempt_budget": 2,
        "next_call": {"cli": "ddflow claim paused-item"},
    }
    text, _ = _decide({**_data(1), "actions": [action]})
    assert "resume paused-item" in text and "ddflow claim paused-item" in text
    assert "controller" in text and "2000" in text


def test_b92_overlong_instruction_does_not_hide_independent_fill():
    resume = {
        "verb": "resume",
        "item": "research-item",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim research-item --repo /a/very/long/repository/path"},
    }
    fill = {
        "verb": "fill",
        "item": "OTHER",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim OTHER"},
    }

    text, _ = _decide({**_data(1, ("OTHER",)), "actions": [resume, fill]}, max_chars=40)

    assert "start: OTHER" in text
    assert "research-item --repo" not in text


def test_b92_overlong_typed_routes_are_suppressed_not_partially_clipped():
    """Roborev 5376: exact commands and approval envelopes are all-or-nothing."""
    action = {
        "verb": "resume",
        "item": "research-item",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim research-item --repo /a/very/long/repository/path"},
    }

    text, _ = _decide({**_data(1), "actions": [action]}, max_chars=40)

    assert text == ""


def test_b92_suppressed_long_route_does_not_start_a_shown_cooldown():
    action = {
        "verb": "resume",
        "item": "research-item",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim research-item --repo /a/very/long/repository/path"},
    }
    now = 1000.0

    text, state = _decide({**_data(1), "actions": [action]}, now=now, max_chars=40)

    assert text == "" and state.get("at") is None
    short, _ = _decide({**_data(1, ("SHORT",)), "actions": []}, state=state, now=now + 1)
    # The cooldown state is passed explicitly: a suppressed hint was never SHOWN.
    assert "start: SHORT" in short


def test_b92_merged_completion_reaches_nudge_without_start_or_slot():
    """Roborev 5324: finishing landed work needs neither a launch template nor a free slot."""
    action = {
        "verb": "complete",
        "item": "merged-item",
        "owner": "controller",
        "state": "actionable",
        "deadline_at": 2000,
        "attempt_budget": 1,
        "next_call": {"cli": "ddflow complete merged-item --agent controller"},
    }

    text, _ = _decide({**_data(0), "actions": [action]})

    assert "complete merged-item" in text
    assert "ddflow complete merged-item --agent controller" in text


def test_b92_actionable_no_worktree_resume_needs_no_aggregate_free_slot():
    """Roborev 5372: row admission is authoritative when trees are full but flight is free."""
    action = {
        "verb": "resume",
        "item": "research-item",
        "owner": "controller",
        "state": "actionable",
        "deadline_at": 2000,
        "attempt_budget": 1,
        "next_call": {"cli": "ddflow claim research-item --agent controller"},
    }

    text, _ = _decide({**_data(0), "actions": [action]})

    assert "resume research-item" in text
    assert "ddflow claim research-item --agent controller" in text


def test_b92_no_worktree_fill_text_does_not_claim_zero_usable_slots():
    action = {
        "verb": "fill",
        "item": "LIGHT",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim LIGHT"},
    }

    text, _ = _decide({**_data(0), "actions": [action]})

    assert "start no-worktree: LIGHT" in text
    assert "0 slots free" not in text


def test_b92_nudge_knob_documents_zero_slot_continuations():
    """Roborev 5331: the knob help must match the continuation behavior it enables."""
    doc = DispatchConfig.__dataclass_fields__["nudge"].metadata["ddflow.knob"].doc

    assert "without a free slot" in doc
    assert "completion" in doc
    assert "question" in doc


def test_b92_zero_global_budget_never_falls_back_to_raw_starts():
    action = {
        "verb": "fill",
        "item": "fix-A",
        "owner": "operator",
        "state": "operator_unavailable",
        "deadline_at": 2000,
        "attempt_budget": 0,
        "next_call": {"cli": "ddflow claim fix-A --agent controller"},
        "question": "Fill fix-A manually; no automatic retry is running.",
    }

    text, _ = _decide({**_data(2, ("fix-A",)), "actions": [action]})

    assert "start:" not in text
    assert "question fix-A" in text


def test_b92_bounded_fill_actions_trim_raw_start_fallback():
    actions = [
        {
            "verb": "fill",
            "item": item,
            "owner": "controller",
            "state": "actionable",
            "next_call": {"cli": f"ddflow claim {item}"},
        }
        for item in ("a", "b")
    ]

    text, _ = _decide({**_data(3, ("a", "b", "c")), "actions": actions})

    assert "start: a, b" in text and "start: a, b, c" not in text


def test_b92_output_budget_help_matches_typed_and_zero_slot_routes():
    chars = DispatchConfig.__dataclass_fields__["nudge_max_chars"].metadata["ddflow.knob"].doc
    items = DispatchConfig.__dataclass_fields__["nudge_max_items"].metadata["ddflow.knob"].doc
    assert "compact" in chars or "compaction" in chars
    assert "suppress" in chars
    assert "pending" in items.lower()
    assert "completion" in items and "no-worktree" in items
    assert "ordinary" in items


def test_b92_shared_resume_budget_help_covers_both_consumers():
    doc = DispatchConfig.__dataclass_fields__["resume_per_lane_h"].metadata["ddflow.knob"].doc

    assert "per-item acquisitions" in doc
    assert "item.paused" in doc and "lease.expired" in doc
    assert "lane.resume" in doc and "session_start=auto" in doc
    assert "0 disables both" in doc


def test_b92_pending_question_reaches_chat_even_when_no_slot_is_free():
    action = {
        "verb": "question",
        "item": "paused-item",
        "owner": "operator",
        "state": "waiting_operator",
        "deadline_at": 2000,
        "attempt_budget": 0,
        "next_call": {"cli": "ddflow approvals ask Qexact"},
        "approval": {"id": "Qexact", "digest": "abc123", "expires_at": "2026-11-26T18:00:00Z"},
    }
    text, _ = _decide({**_data(0), "actions": [action]})
    assert "question paused-item" in text and "ddflow approvals ask Qexact" in text
    for needle in ("Qexact", "abc123", "2026-11-26T18:00:00Z"):
        assert needle in text


def test_b92_pending_question_shares_the_hint_with_independent_work():
    question = {
        "verb": "question",
        "item": "fix-A",
        "owner": "operator",
        "deadline_at": 2000,
        "attempt_budget": 0,
        "next_call": {"cli": "ddflow approvals ask Qexact"},
        "approval": {"id": "Qexact", "digest": "abc123", "expires_at": "2026-11-26T18:00:00Z"},
    }
    fill = {
        "verb": "fill",
        "item": "fix-B",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow claim fix-B"},
    }

    text, _ = _decide({**_data(1, ("fix-B",)), "actions": [question, fill]})

    assert "question fix-A" in text and "Qexact/abc123" in text
    assert "start: fix-B" in text


def test_b92_pending_question_shares_recovery_and_completion_hints():
    question = {
        "verb": "question",
        "item": "fix-B",
        "owner": "operator",
        "next_call": {"cli": "ddflow approvals ask Qlater"},
        "approval": {"id": "Qlater", "digest": "def456", "expires_at": "2026-11-28T00:00:00Z"},
    }
    for verb in ("recover", "complete"):
        action = {
            "verb": verb,
            "item": "fix-A",
            "owner": "controller",
            "state": "actionable",
            "next_call": {"cli": f"ddflow {verb} fix-A"},
        }
        text, _ = _decide({**_data(1), "actions": [action, question]})
        assert f"{verb} fix-A" in text
        assert "question fix-B" in text
        assert "Qlater/def456/2026-11-28T00:00:00Z" in text
        assert "ddflow approvals ask Qlater" in text


def test_b92_compact_manual_question_never_becomes_an_autonomous_claim():
    """Roborev 5390: unavailable compaction keeps its manual state and zero budget."""
    action = {
        "verb": "fill",
        "item": "fix-A",
        "owner": "operator",
        "state": "operator_unavailable",
        "attempt_budget": 0,
        "next_call": {"cli": "ddflow claim fix-A --repo /a/very/long/checkout/path"},
        "question": (
            "Fill fix-A manually before 2000: ddflow claim fix-A --repo /a/very/long/checkout/path. "
            "The configured controller action/attempt budget is zero; no automatic retry is running."
        ),
    }
    data = {**_data(1), "actions": [action]}
    limit = len(N._plan_text(data, 1, 2)) - 1

    text, _ = _decide(data, max_chars=limit)

    assert "manual question fill fix-A" in text
    assert "attempt_budget=0" in text
    assert action["next_call"]["cli"] in text
    assert "start: fix-A" not in text


def test_b92_compact_hint_preserves_exact_question_and_recovery_routes():
    """Duck#14: optional prose shrinks before exact routes or question identity disappear."""
    question = {
        "verb": "question",
        "item": "fix-B",
        "owner": "operator",
        "next_call": {"cli": "ddflow approvals ask Qcompact"},
        "approval": {"id": "Qcompact", "digest": "abc123", "expires_at": "2026-11-28T00:00:00Z"},
    }
    recover = {
        "verb": "recover",
        "item": "fix-A",
        "owner": "controller",
        "state": "actionable",
        "deadline_at": 2000,
        "attempt_budget": 1,
        "next_call": {"cli": "locked"},  # replaced below by a target-preserving route
    }
    recover["next_call"]["cli"] = (
        "ddflow recover --item fix-A --adopt --repo /a/very/long/checkout/path"
    )
    data = {**_data(1), "actions": [recover, question]}
    limit = len("; ".join(N._compact_operation(action) for action in (recover, question)))
    assert limit < len(N._plan_text(data, 1, 2))

    text, _ = _decide(data, max_chars=limit)

    assert "Qcompact/abc123/2026-11-28T00:00:00Z" in text
    assert "ddflow approvals ask Qcompact" in text
    assert recover["next_call"]["cli"] in text
    assert len(text) <= limit


def test_b92_route_less_question_does_not_hide_an_executable_recovery():
    """RD#2: an empty route is not a continuation and must not suppress independent work."""
    empty = {
        "verb": "question",
        "item": "fix-A",
        "owner": "op",
        "next_call": {"tool": "AskUserQuestion"},
    }
    recover = {
        "verb": "recover",
        "item": "fix-B",
        "owner": "controller",
        "state": "actionable",
        "next_call": {"cli": "ddflow recover --item fix-B --plan"},
    }
    text, _ = _decide({**_data(1), "actions": [empty, recover], "starts": [{"item": "fix-C"}]})
    assert "recover fix-B" in text and "ddflow recover --item fix-B --plan" in text


def test_b92_exact_question_surfaces_even_without_a_cli_route():
    """Delta-RD#8: a valid person decision is not route-less merely because the transport differs."""
    action = {
        "verb": "question",
        "item": "fix-A",
        "owner": "op",
        "deadline_at": 2000,
        "attempt_budget": 0,
        "question": "Approve exactly this state?",
        "next_call": {"tool": "AskUserQuestion"},
        "approval": {"id": "ap-77", "digest": "d1", "expires_at": "2026-11-26T18:00:00Z"},
    }
    text, _ = _decide({**_data(0), "actions": [action]})
    assert "question fix-A" in text and "Approve exactly this state?" in text
    for needle in ("ap-77", "d1", "2026-11-26T18:00:00Z"):
        assert needle in text


def _unavailable_resume():
    return {
        "verb": "resume",
        "item": "PAUSED",
        "owner": "operator",
        "state": "operator_unavailable",
        "question": "Resume PAUSED manually before 2000: ddflow claim PAUSED; no automatic retry.",
        "next_call": {"cli": "ddflow claim PAUSED"},
    }


def test_b92_unavailable_resume_falls_through_to_independent_work():
    text, _ = _decide(
        {**_data(1), "actions": [_unavailable_resume()], "starts": [{"item": "fix-C"}]}
    )
    assert "fix-C" in text and "resume PAUSED" not in text and "question PAUSED" not in text


def test_b92_unavailable_resume_cannot_reappear_as_its_raw_start():
    text, _ = _decide({**_data(1, ("PAUSED",)), "actions": [_unavailable_resume()]})

    assert "start: PAUSED" not in text
    assert "question PAUSED" in text


def test_b92_unavailable_resume_does_not_hide_unrelated_raw_starts():
    text, _ = _decide({**_data(1, ("PAUSED", "OTHER")), "actions": [_unavailable_resume()]})

    assert "start: OTHER" in text and "start: PAUSED" not in text
    assert "question PAUSED" not in text


def test_b92_unavailable_resume_degrades_to_manual_question_without_independent_work():
    text, _ = _decide({**_data(1), "actions": [_unavailable_resume()]})
    assert "question PAUSED" in text and "no automatic retry" in text
    assert "resume PAUSED" not in text


def test_steer_moves_ride_along_but_never_trigger():
    mv = ({"verb": "RESUME", "lane": "lane-x", "text": ""},)
    assert _decide(_data(0, (), mv))[0] == ""
    assert "RESUME lane-x" in _decide(_data(1, ("a",), mv))[0]


def test_state_round_trip_and_corrupt_state_is_empty(tmp_path: Path):
    N.save_state(tmp_path, {"fp": "abc", "at": 5.0})
    assert N.load_state(tmp_path) == {"fp": "abc", "at": 5.0}
    N.state_path(tmp_path).write_text("not json")
    assert N.load_state(tmp_path) == {}


def _cfg(tmp_path: Path, on: bool = True) -> Config:
    cfg = Config.load(tmp_path)
    cfg.dispatch.nudge = on
    return cfg


def _patch(data=None, boom=False):
    def fake(repo, **kw):
        if boom:
            raise RuntimeError("planner down")
        assert kw.get("briefs") is False  # the hint never renders launch briefs
        return SimpleNamespace(exit=0, data=data)

    return fake


def test_for_hook_off_by_default_emits_nothing(tmp_path, monkeypatch):
    assert Config.load(tmp_path).dispatch.nudge is False
    fake = _patch(_data(2, ("a",)))
    assert N.for_hook(tmp_path, "prompt", "me", plan=fake, cfg=_cfg(tmp_path, on=False)) == ""


def test_for_hook_emits_once_per_state_and_persists(tmp_path, monkeypatch):
    fake = _patch(_data(1, ("a",)))
    cfg = _cfg(tmp_path)
    assert (
        N.for_hook(tmp_path, "prompt", "me", plan=fake, cfg=cfg, now=100.0)
        == "1 slot free; start: a"
    )
    assert N.for_hook(tmp_path, "prompt", "me", plan=fake, cfg=cfg, now=200.0) == ""
    assert json.loads(N.state_path(tmp_path).read_text())["fp"]


def test_for_hook_failure_never_blocks_the_session(tmp_path, monkeypatch):
    fake = _patch(boom=True)
    assert N.for_hook(tmp_path, "prompt", "me", plan=fake, cfg=_cfg(tmp_path)) == ""


def test_for_hook_unwritable_state_stays_silent_rather_than_repeat(tmp_path, monkeypatch):
    # Each hook is a fresh process: a line whose fingerprint cannot be recorded would be shown
    # again at every prompt. A hint that cannot be remembered is not shown (never nags, never raises).
    fake = _patch(_data(1, ("a",)))
    monkeypatch.setattr(N, "save_state", lambda *a, **k: (_ for _ in ()).throw(OSError("ro")))
    for now in (100.0, 5000.0):
        assert N.for_hook(tmp_path, "prompt", "me", plan=fake, cfg=_cfg(tmp_path), now=now) == ""


def test_hook_prompt_handler_carries_the_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(H.N, "for_hook", lambda repo, event, agent, **k: f"hint:{event}")
    plan = SimpleNamespace(inject=("session_start", "prompt"))
    p = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="")
    monkeypatch.setattr(H, "_prompt_core", lambda *a: SimpleNamespace(data={"result": "recorded"}))
    res = H._on_prompt(tmp_path, "me", p, plan)
    assert res.context == "hint:prompt"


def test_dry_run_computes_no_nudge(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(H.N, "for_hook", lambda *a, **k: called.append(1) or "x")
    plan = SimpleNamespace(inject=("prompt",))
    p = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="")
    assert H._on_prompt(tmp_path, "me", p, plan, dry_run=True).context == ""
    assert not called


@pytest.mark.parametrize(
    "knob", ["nudge", "nudge_cooldown_s", "nudge_max_chars", "nudge_max_items"]
)
def test_knobs_are_declared_and_documented(knob):
    from ddflow.config import KNOB_DOCS

    assert f"dispatch.{knob}" in KNOB_DOCS


def test_quiet_moment_does_not_reset_the_cooldown():
    _, st = _decide(_data(1, ("a",)))
    _, st = _decide(_data(0, ()), st, now=1000.0 + 5)  # quiet: clears the fingerprint only
    text, _ = _decide(_data(1, ("b",)), st, now=1000.0 + 10)
    assert text == ""


@pytest.mark.parametrize("cap", [1, 2, 3])
def test_tiny_max_chars_is_never_exceeded(cap):
    text, _ = _decide(_data(1, ("abcdef",)), max_chars=cap)
    assert len(text) == cap


def test_person_owned_resume_ask_still_nudges():
    """Roborev 7725: a resume waiting on the operator is shown, not dropped."""
    action = {
        "verb": "resume",
        "mode": "ask",
        "item": "PAUSED",
        "owner": "operator",
        "state": "waiting_operator",
        "attempt_budget": 1,
        "next_call": {"cli": "ddflow claim PAUSED --repo /r"},
        "question": "Resume explicitly: ddflow claim PAUSED",
    }
    text = N._plan_text({**_data(0), "actions": [action]}, 0, 2)
    assert "resume PAUSED" in text and "ddflow claim PAUSED" in text
