"""AA-claude-stream-rules: ddflow ships stream rules for `claude -p --output-format stream-json`.

The falsifier: before this item `prepare.stream_rules("claude", ...)` found no file, so a claude
lane reported no events: no session id for resume, no final text, no usage (the budget stop was
cap-unenforced although claude reports USD in `total_cost_usd`).

claude says the turn's end AND its cost on ONE `result` line, while the lane counts cost from
`usage` events (budget stop, lane.ended) and a run without `settled` classifies `no_result`. A
stream rule may therefore emit several events from one line (`emit = ["usage", "settled"]`).

probes/ holds a RECORDED, redacted run (2026-11-26, claude 2.1.330, operator-consented): -p with
stream-json needs --verbose, and the success stream maps as the rules say. The top-level fixtures are
hand-written for what one tiny run could not show (a tool call, an is_error result); meta.json says
which file is which. No real claude runs in this suite, only the fake agent.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from ddflow.adapters import lanes as L
from ddflow.config import Config
from ddflow.infra import paths
from ddflow.services import harnessreg as HR
from ddflow.services import lane_headless as lh
from ddflow.services.engines import EngineError
from ddflow.services.engines import stream_map as SM
from ddflow.services.lanes import budgetstop as BS
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import prepare as PR

FIX = Path(__file__).parent / "fixtures" / "streams" / "claude"
PROBES = FIX / "probes"
FAKE_AGENT = Path(__file__).parent / "fixtures" / "lane_driver" / "fake_agent.py"
SESSION = "c-sess-0001"


def _rules(tmp_path):
    got = PR.stream_rules("claude", tmp_path, Config())
    assert isinstance(got, tuple), got
    return got


def _lines(name: str) -> list[str]:
    return (FIX / name).read_text().splitlines()


def _events(tmp_path, name: str) -> list[SM.Event]:
    rules, _ = _rules(tmp_path)
    return list(SM.map_stream(_lines(name), rules))


# --- the packaged file ---------------------------------------------------------------------------


def test_a_project_with_no_stream_file_gets_the_packaged_claude_rules(tmp_path):
    rules, note = _rules(tmp_path)
    assert rules and "packaged" in note and "claude.toml" in note


def test_a_project_file_still_replaces_the_packaged_claude_rules(tmp_path):
    d = tmp_path / Config().lanes.stream_rules_dir
    d.mkdir(parents=True)
    (d / "claude.toml").write_text(
        '[[rule]]\nemit = "error"\nwhen = { path = "type", equals = "boom" }\nfields = {}\n'
    )
    rules, note = _rules(tmp_path)
    assert [r.emit for r in rules] == ["error"] and "packaged" not in note


# --- the success turn ----------------------------------------------------------------------------


def test_the_ok_turn_maps_to_started_progress_tool_then_usage_and_settled(tmp_path):
    evs = _events(tmp_path, "ok-tool-turn.jsonl")
    assert [e.event for e in evs] == [
        "started", "progress", "tool", "progress", "usage", "settled",
    ]  # fmt: skip


def test_the_init_line_carries_the_session_id_and_the_model(tmp_path):
    started = _events(tmp_path, "ok-tool-turn.jsonl")[0]
    assert started.fields == {"session": SESSION, "model": "claude-model-x"}


def test_a_tool_use_block_names_the_tool_and_its_id(tmp_path):
    tool = _events(tmp_path, "ok-tool-turn.jsonl")[2]
    assert tool.fields == {"name": "mcp__ddflow__ddflow_brief", "id": "toolu-1"}


def test_assistant_text_is_progress_carrying_the_text(tmp_path):
    evs = _events(tmp_path, "ok-tool-turn.jsonl")
    assert evs[1].fields["text"] == "Reading the brief first."
    assert evs[3].fields["text"] == "Done: nothing ready."


def test_the_result_line_is_usage_with_the_usd_cost_and_settled_with_the_final_text(tmp_path):
    usage, settled = _events(tmp_path, "ok-tool-turn.jsonl")[-2:]
    assert usage.fields["cost"] == 0.0123
    assert usage.fields["input_tokens"] == 300 and usage.fields["output_tokens"] == 38
    assert usage.fields["cache_read"] == 1200
    assert settled.fields["text"] == "Done: nothing ready."
    assert settled.fields["session"] == SESSION and settled.fields["status"] == "success"


def test_lane_ended_reads_the_usd_cost_so_the_cost_basis_is_usd(tmp_path):
    use = EN.usage_of(_events(tmp_path, "ok-tool-turn.jsonl"))
    assert use.cost_usd == pytest.approx(0.0123)


# --- the failure turn ----------------------------------------------------------------------------


def test_an_is_error_result_is_an_error_with_its_cost_and_never_settled(tmp_path):
    evs = _events(tmp_path, "error-result.jsonl")
    assert [e.event for e in evs] == ["started", "usage", "error"]
    err = evs[2]
    assert err.fields["message"] == "API Error: 401 authentication failed"
    assert err.fields["status"] == "error_during_execution"
    assert evs[1].fields["cost"] == 0


@pytest.mark.parametrize("is_error", [False, None])
def test_an_error_subtype_is_an_error_whatever_is_error_says(tmp_path, is_error):
    """The turn-capped result's is_error was never seen: the subtype decides (review finding)."""
    rules, _ = _rules(tmp_path)
    raw = {"type": "result", "subtype": "error_max_turns", "session_id": SESSION,
           "total_cost_usd": 0.5, "usage": {"input_tokens": 1, "output_tokens": 2}}  # fmt: skip
    if is_error is not None:
        raw["is_error"] = is_error
    got = SM.map_line_all(json.dumps(raw), rules)
    assert [e.event for e in got] == ["usage", "error"]
    assert got[0].fields["cost"] == 0.5 and got[1].fields["status"] == "error_max_turns"


def test_unmapped_lines_are_skipped_never_fatal(tmp_path):
    rules, _ = _rules(tmp_path)
    for line in (
        _lines("ok-tool-turn.jsonl")[3],  # the user tool_result line
        '{"type":"stream_event","event":{"type":"content_block_delta"}}',
        '{"type":"brand-new","x":1}',
        "not json",
        "",
    ):
        assert SM.map_line_all(line, rules) == ()


def test_the_rules_emit_only_canonical_events():
    doc = (paths.package_dir() / "templates" / "streams.d" / "claude.toml").read_text()
    assert "--verbose" in doc and "2026-11-26" in doc  # the probed fact is named where it bites
    rules = SM.parse_rules(__import__("tomllib").loads(doc)["rule"])
    assert {e for r in rules for e in r.emits} <= set(SM.EVENTS)


def test_the_fixture_notes_separate_the_capture_from_the_hand_written_lines():
    meta = json.loads((FIX / "meta.json").read_text())
    # the set as a whole is not all captures: the per-file lists decide
    assert meta["_meta"]["recorded"] is False and meta["_meta"]["synthetic"] is True
    rec = meta["_meta"]["recorded_files"]
    assert rec == [
        "probes/p01-reply-ok-no-verbose.json",
        "probes/p02-reply-ok-verbose.jsonl",
        "probes/p03-read-tool-verbose.jsonl",
        "probes/p04-read-tool-max-turns-1.jsonl",
    ]
    assert sorted(meta["_meta"]["synthetic_files"]) == ["error-result.jsonl", "ok-tool-turn.jsonl"]
    assert all((FIX / f).is_file() for f in rec + meta["_meta"]["synthetic_files"])
    assert not any("--verbose" in f for f in meta["_meta"]["open_facts"])


# --- the recorded capture (operator-consented, 2026-11-26, claude 2.1.330, redacted) --------------


def _probe_lines() -> list[str]:
    return (PROBES / "p02-reply-ok-verbose.jsonl").read_text().splitlines()


def test_without_verbose_claude_prints_nothing_so_the_descriptor_passes_verbose():
    p01 = json.loads((PROBES / "p01-reply-ok-no-verbose.json").read_text())
    assert p01["exit_code"] == 1 and p01["stdout"] == "" and "--verbose" in p01["stderr"]
    h = HR.get("claude")
    assert "--verbose" in h.headless.argv
    assert not any("--verbose" in u for u in h.verified.unverified)


def test_the_capture_maps_to_started_progress_then_usage_and_settled(tmp_path):
    rules, _ = _rules(tmp_path)
    evs = list(SM.map_stream(_probe_lines(), rules))
    assert [e.event for e in evs] == ["started", "progress", "progress", "usage", "settled"]
    started, usage, settled = evs[0], evs[3], evs[4]
    assert started.fields["session"] == settled.fields["session"]
    assert started.fields["model"]
    assert usage.fields["cost"] > 0 and usage.fields["output_tokens"] > 0
    assert settled.fields["text"] == "ok" and settled.fields["status"] == "success"
    assert EN.usage_of(evs).cost_usd == pytest.approx(usage.fields["cost"])


def test_the_captures_other_lines_are_skipped_not_misread(tmp_path):
    """thinking_tokens and post_turn_summary system lines and the rate_limit_event carry no
    canonical event; the thinking block is progress with no text (its text is not kept)."""
    rules, _ = _rules(tmp_path)
    by_type = {}
    for ln in _probe_lines():
        raw = json.loads(ln)
        by_type.setdefault((raw["type"], raw.get("subtype")), []).append(SM.map_line_all(ln, rules))
    for key in (("system", "thinking_tokens"), ("system", "post_turn_summary"),
                ("rate_limit_event", None)):  # fmt: skip
        assert all(got == () for got in by_type[key]), key
    thinking = by_type[("assistant", None)][0]
    assert [e.event for e in thinking] == ["progress"] and "text" not in thinking[0].fields


def test_the_capture_is_redacted():
    raw = (PROBES / "p02-reply-ok-verbose.jsonl").read_text()
    assert "/home/" not in raw and '"credential_expires_at":null' in raw
    assert '"signature":"<redacted>"' in raw


def test_a_lane_replaying_the_capture_ends_ok_with_its_session(tmp_path):
    rules, _ = _rules(tmp_path)
    argv = (sys.executable, str(FAKE_AGENT), str(PROBES / "p02-reply-ok-verbose.jsonl"))
    lane = lh.ProcessHeadless()
    h = lane.start(L.LaunchSpec(name="cl", argv=argv, stream_rules=rules, stop_grace_s=2))
    assert not isinstance(h, L.Result), h
    evs = list(lane.events(h, idle_s=5))
    st = _settle(lane, h)
    assert (
        st.session == evs[0].fields["session"] and EN.classify(st, usage=EN.usage_of(evs)) == EN.OK
    )
    lane.stop(h)


# --- a lane: the fake agent replays the fixture through the real headless driver ------------------


def _lane(tmp_path, name: str, exit_code: int = 0):
    rules, _ = _rules(tmp_path)
    argv = (sys.executable, str(FAKE_AGENT), str(FIX / name), "--exit", str(exit_code))
    lane = lh.ProcessHeadless()
    h = lane.start(L.LaunchSpec(name="cl", argv=argv, stream_rules=rules, stop_grace_s=2))
    assert not isinstance(h, L.Result), h
    return lane, h


def _settle(lane, h):
    deadline = time.monotonic() + 10
    while lane.status(h).state == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    return lane.status(h)


def test_a_claude_lane_advertises_usage_and_tool_events(tmp_path):
    lane, h = _lane(tmp_path, "ok-tool-turn.jsonl")
    assert {"usage", "tool_events"} <= h.capabilities
    lane.stop(h)


def test_a_claude_lane_records_every_event_of_the_result_line_and_ends_ok(tmp_path):
    lane, h = _lane(tmp_path, "ok-tool-turn.jsonl")
    evs = list(lane.events(h, idle_s=5))
    assert [e.event for e in evs][-2:] == ["usage", "settled"]
    assert [e.seq for e in evs] == list(range(1, len(evs) + 1))
    st = _settle(lane, h)
    assert (st.state, st.exit_code, st.session) == ("exited", 0, SESSION)
    assert st.detail != EN.NO_RESULT_DETAIL
    assert EN.classify(st, usage=EN.usage_of(evs)) == EN.OK
    lane.stop(h)


def test_the_budget_stop_is_enforced_from_the_result_cost(tmp_path):
    lane, h = _lane(tmp_path, "ok-tool-turn.jsonl")
    seen = []
    v = BS.enforce(lane, h, budget_usd=0.01, record=lambda k, d: seen.append(k))
    assert v.outcome == BS.STOPPED and v.spent == pytest.approx(0.0123)
    assert BS.RECORD_UNENFORCED not in seen
    lane.stop(h)


# --- the engine: one line may emit several events ------------------------------------------------


def _one(emit) -> tuple[SM.Rule, ...]:
    return SM.parse_rules(
        [{"when": {"path": "type", "equals": "r"}, "emit": emit, "fields": {"c": "c"}}]
    )


def test_a_rule_may_emit_a_list_of_events_with_the_same_fields():
    rules = _one(["usage", "settled"])
    got = SM.map_line_all('{"type":"r","c":2}', rules)
    assert [(e.event, e.fields) for e in got] == [("usage", {"c": 2}), ("settled", {"c": 2})]
    assert rules[0].emit == "usage" and rules[0].emits == ("usage", "settled")


def test_map_line_keeps_returning_the_first_event():
    assert SM.map_line('{"type":"r","c":2}', _one(["usage", "settled"])).event == "usage"
    assert SM.map_line('{"type":"x"}', _one("usage")) is None


@pytest.mark.parametrize(
    "bad",
    [[], ["usage", "usage"], ["usage", "nonsense"], [1], "nonsense",
     ["settled", "usage"], ["error", "usage"], ["error", "settled"]],
)  # fmt: skip
def test_a_bad_emit_list_is_refused(bad):
    with pytest.raises(EngineError):
        _one(bad)


def test_a_turn_end_alone_or_last_in_a_list_is_accepted():
    assert _one("settled")[0].emits == ("settled",)
    assert _one(["tool", "usage", "error"])[0].emits == ("tool", "usage", "error")


# --- the unverified --verbose fact: a claude that prints no stream line is visible, never ok -------


def test_a_lane_whose_claude_prints_no_stream_line_is_unenforced_and_not_ok(tmp_path):
    """If -p stream-json without --verbose prints nothing on stdout and exits non-zero (the open
    fact), the lane reports no events, the budget is cap-unenforced and the run is not ok."""
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    rules, _ = _rules(tmp_path)
    argv = (sys.executable, str(FAKE_AGENT), str(empty), "--exit", "1",
            "--stderr", "Error: stream-json output requires --verbose")  # fmt: skip
    lane = lh.ProcessHeadless()
    h = lane.start(L.LaunchSpec(name="cl", argv=argv, stream_rules=rules, stop_grace_s=2))
    assert not isinstance(h, L.Result), h
    seen = []
    v = BS.enforce(lane, h, budget_usd=1.0, record=lambda k, d: seen.append(k))
    assert v.outcome == BS.CAP_UNENFORCED and BS.RECORD_UNENFORCED in seen
    st = _settle(lane, h)
    assert st.events == 0 and EN.classify(st) != EN.OK
    lane.stop(h)


def test_a_text_block_before_a_tool_call_on_one_line_keeps_the_call(tmp_path):
    """A [text, tool_use] line (not seen in the capture) keeps both: the text as progress, then the call."""
    rules, _ = _rules(tmp_path)
    line = json.dumps({"type": "assistant", "session_id": SESSION, "message": {"content": [
        {"type": "text", "text": "Now editing."},
        {"type": "tool_use", "id": "toolu-2", "name": "Edit", "input": {}},
    ]}})  # fmt: skip
    got = SM.map_line_all(line, rules)
    assert [e.event for e in got] == ["progress", "tool"]
    assert got[0].fields["text"] == "Now editing."
    assert got[1].fields["name"] == "Edit" and got[1].fields["id"] == "toolu-2"


# --- the recorded tool runs (AA-claude-tool-capture, consented 2026-11-26) ------------------------


def _probe(name: str) -> list[str]:
    return (PROBES / name).read_text().splitlines()


def test_the_recorded_tool_run_maps_tool_then_progress_then_usage_and_settled(tmp_path):
    rules, _ = _rules(tmp_path)
    evs = list(SM.map_stream(_probe("p03-read-tool-verbose.jsonl"), rules))
    assert [e.event for e in evs] == ["started", "tool", "progress", "usage", "settled"]
    assert evs[1].fields["name"] == "Read" and evs[1].fields["id"].startswith("toolu_")
    assert evs[3].fields["cost"] > 0 and evs[4].fields["text"] == "scratch"


def test_the_recorded_turn_cap_is_usage_then_error_never_settled(tmp_path):
    rules, _ = _rules(tmp_path)
    evs = list(SM.map_stream(_probe("p04-read-tool-max-turns-1.jsonl"), rules))
    assert [e.event for e in evs] == ["started", "tool", "usage", "error"]
    assert evs[3].fields["status"] == "error_max_turns" and "message" not in evs[3].fields
    assert evs[2].fields["cost"] > 0


def test_a_lane_replaying_the_turn_cap_with_its_exit_code_is_not_ok(tmp_path):
    rules, _ = _rules(tmp_path)
    argv = (sys.executable, str(FAKE_AGENT), str(PROBES / "p04-read-tool-max-turns-1.jsonl"),
            "--exit", "1")  # fmt: skip
    lane = lh.ProcessHeadless()
    h = lane.start(L.LaunchSpec(name="cl", argv=argv, stream_rules=rules, stop_grace_s=2))
    assert not isinstance(h, L.Result), h
    evs = list(lane.events(h, idle_s=5))
    st = _settle(lane, h)
    assert st.exit_code == 1 and EN.classify(st, usage=EN.usage_of(evs)) != EN.OK
    assert EN.usage_of(evs).cost_usd > 0
    lane.stop(h)


def test_the_tool_captures_are_redacted():
    for name in ("p03-read-tool-verbose.jsonl", "p04-read-tool-max-turns-1.jsonl"):
        raw = (PROBES / name).read_text()
        assert "/home/" not in raw and "/probe/w" in raw, name
