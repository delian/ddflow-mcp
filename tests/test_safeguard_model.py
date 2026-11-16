"""P-safeguards.model: the safeguard record kind (D-safeguards)."""

from __future__ import annotations

import pytest

import ddflow.api.records as R
import ddflow.core.safeguards as S

OK = {"title": "No pushes", "text": "never push", "trigger": "claim", "action": "inject"}


@pytest.fixture
def kind():
    return R.KINDS["safeguard"]


def test_the_kind_is_declared_on_the_shared_descriptor(kind):
    assert kind.def_kind == "safeguard" and not kind.surfaced
    assert {"trigger", "audience", "action", "params", "non_waivable", "cites"} <= {
        f.name for f in kind.fields
    }
    assert {"envelope_allowed_tools", "envelope_max_turns", "envelope_max_spend"} <= {
        f.name for f in kind.fields
    }
    assert kind.search and kind.recall and kind.resource


def test_add_show_edit_remove_roundtrip(repo, kind):
    assert R.record_add(repo, kind, "s1", OK).exit == 0
    assert R.record_show(repo, kind, "s1").data["fields"]["trigger"] == "claim"
    assert R.record_edit(repo, kind, "s1", {"text": "never push, ever"}).exit == 0
    assert R.record_remove(repo, kind, "s1", reason="done").exit == 0


@pytest.mark.parametrize("trigger", ["nowhere", "gate:", "Claim"])
def test_a_bad_trigger_is_refused(repo, kind, trigger):
    out = R.record_add(repo, kind, "s1", {**OK, "trigger": trigger})
    assert out.exit != 0 and "trigger" in out.reason


def test_gate_trigger_and_audience_grammar(repo, kind):
    ok = {**OK, "trigger": "gate:ci", "audience": ["role:implementer", "harness:claude"]}
    assert R.record_add(repo, kind, "s1", ok).exit == 0
    bad = R.record_add(repo, kind, "s2", {**OK, "audience": ["everyone"]})
    assert bad.exit != 0 and "audience" in bad.reason


def test_an_unknown_action_and_a_bad_envelope_are_refused(repo, kind):
    assert R.record_add(repo, kind, "s1", {**OK, "action": "explode"}).exit != 0
    assert R.record_add(repo, kind, "s2", {**OK, "envelope_max_turns": 0}).exit != 0
    assert R.record_add(repo, kind, "s3", {**OK, "envelope_max_spend": "lots"}).exit != 0
    assert R.record_add(repo, kind, "s4", {**OK, "envelope_max_spend": "2.50"}).exit == 0


def test_default_trigger_comes_from_the_knob(repo, kind):
    assert R.record_add(repo, kind, "s1", {"title": "t"}).exit == 0
    assert R.record_show(repo, kind, "s1").data["fields"]["trigger"] == "session_start"


def test_text_is_capped_by_the_knob(repo, kind):
    out = R.record_add(repo, kind, "s1", {**OK, "text": "x" * 601})
    assert out.exit != 0 and "max_text_chars" in out.reason


def test_a_blocking_safeguard_at_an_unenforceable_door_is_stored_with_a_note(repo, kind):
    out = R.record_add(repo, kind, "s1", {**OK, "trigger": "session_start", "action": "refuse"})
    assert out.exit == 0
    assert "cannot enforce here" in R.record_show(repo, kind, "s1").data["fields"]["enforce_note"]
    R.record_add(repo, kind, "s2", {**OK, "trigger": "merge", "action": "refuse"})
    assert not R.record_show(repo, kind, "s2").data["fields"]["enforce_note"]


def test_core_notes_only_where_the_door_cannot_refuse():
    levels = {"claude": True, "aider": False}
    assert "aider" in S.enforcement_note("pre_tool", "refuse", levels)
    assert S.enforcement_note("pre_tool", "inject", levels) == ""
    assert S.enforcement_note("claim", "cap", levels) == ""
    assert not S.active_on({"trigger": "pre_tool", "action": "refuse"}, "aider", levels)
    assert S.active_on({"trigger": "pre_tool", "action": "refuse"}, "claude", levels)


def test_weakening_is_named():
    base = {"action": "refuse", "non_waivable": True, "envelope_max_turns": 5}
    assert "refuse -> inject" in S.weakening(base, {**base, "action": "inject"})
    assert "non-waivable" in S.weakening(base, {**base, "non_waivable": False})
    assert "max_turns widened" in S.weakening(base, {**base, "envelope_max_turns": 9})
    assert S.weakening(base, {**base, "envelope_max_turns": 3}) == ""
    assert "removed" in S.weakening(base, {})


def test_an_agent_files_only_the_allowed_actions(repo, kind, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", "worker-1")
    refused = R.record_add(repo, kind, "s1", {**OK, "action": "refuse"}, agent="worker-1")
    assert refused.exit != 0 and "agent may file only" in refused.reason
    assert R.record_add(repo, kind, "s2", OK, agent="worker-1").exit == 0


def test_a_door_injects_whole_lines_within_the_cap_and_counts_the_rest():
    gs = [{"title": f"s{i}", "text": "x" * 20} for i in range(5)]
    out = S.door_text(gs, 60)
    assert out.splitlines()[0].startswith("- s0: x")
    assert "more safeguard(s) cut at 60 characters" in out
    assert len(out.splitlines()) == 3  # two kept, one count line
    assert S.door_text(gs, 10_000).count("\n") == 4


def test_door_text_reads_the_knob(repo):
    import ddflow.api.safeguards as A

    out = A.door_text(repo, [{"title": "a", "text": "b"}])
    assert out == "- a: b"
