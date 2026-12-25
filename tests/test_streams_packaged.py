"""HR-streams: a harness ships its own stream rules in the package (data), a project's file
overrides them, and the Hermes mapping carries ONLY what the probes verified.

The falsifier: before this item `prepare.stream_rules("hermes", ...)` found no file in a project
without `.ddflow/streams.d/hermes.toml` and the lane reported no events. The Hermes shapes come
from the 2026-11-24 probe fixture (v0.23.3, the no-provider failure path: a `system`/`init` line
and a `result` line with `exit_code` 1 and an `error`). Tool-call and usage events of a
successful turn were NOT probed: no rule invents them.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from ddflow.adapters.lanes import LaunchSpec
from ddflow.config import Config
from ddflow.infra import paths
from ddflow.services import harnessreg as HR
from ddflow.services import lane_headless as LH
from ddflow.services import streams as ST
from ddflow.services.engines import stream_map as SM
from ddflow.services.engines.safety import EngineError
from ddflow.services.lanes import prepare as PR
from ddflow.services.spawn import result as RES

PROBE = (
    Path(__file__).parent / "fixtures" / "harness" / "hermes" / "probes" / "p01-oneshot-nokey.json"
)


def _probe_lines() -> list[str]:
    """The cold run's stdout of the probe: its JSON lines, as Hermes printed them."""
    out = json.loads(PROBE.read_text())["stdout"]
    cold = out.split("--cold-out\n", 1)[1].split("--cold-err", 1)[0]
    return [ln for ln in cold.splitlines() if ln.startswith("{")]


def _rules(repo: Path, harness: str = "hermes"):
    got = PR.stream_rules(harness, repo, Config())
    assert isinstance(got, tuple), got
    return got


def test_a_project_with_no_stream_file_gets_the_packaged_hermes_rules(tmp_path):
    rules, note = _rules(tmp_path)
    assert len(rules) >= 2 and "packaged" in note and "hermes.toml" in note


def test_the_probe_stream_maps_to_started_then_an_error(tmp_path):
    rules, _ = _rules(tmp_path)
    lines = _probe_lines()
    assert len(lines) == 2, lines
    got = [SM.map_line(ln, rules) for ln in lines]
    assert [e.event for e in got if e] == ["started", "error"]
    assert got[1].fields["message"] == "credentials or agent init failed"
    assert got[1].fields["exit_code"] == 1


def test_the_init_line_carries_the_session_and_the_model(tmp_path):
    rules, _ = _rules(tmp_path)
    ev = SM.map_line('{"type":"system","subtype":"init","model":"m-1","session_id":"s-9"}', rules)
    assert ev.event == "started" and ev.fields == {"session": "s-9", "model": "m-1"}


def test_a_result_without_an_error_settles_the_turn(tmp_path):
    """A result line with no `error` is the turn's end: the shape is the verified one, the text
    and token fields come from the same line."""
    rules, _ = _rules(tmp_path)
    ev = SM.map_line(
        '{"type":"result","exit_code":0,"text":"ok","tokens":{"total":7},"duration_ms":5}', rules
    )
    assert ev.event == "settled" and ev.fields["text"] == "ok"


def test_an_unknown_event_is_ignored_not_fatal(tmp_path):
    rules, _ = _rules(tmp_path)
    for line in (
        '{"type":"tool_result","name":"terminal","output":"x"}',
        '{"type":"text","text":"hi"}',
        '{"type":"brand-new","x":1}',
        "not json at all",
        "",
        "[1, 2]",
    ):
        assert SM.map_line(line, rules) is None


def test_the_success_path_of_the_lan_probe_maps_to_started_tool_settled(tmp_path):
    """A real turn through the LAN DeepSeek endpoint (2026-11-24): init, a terminal tool call, its
    result, text, then the result line with tokens."""
    rules, _ = _rules(tmp_path)
    fx = json.loads((PROBE.parent / "lan" / "m3-tool-and-cwd.json").read_text())["stdout"]
    lines = [
        ln
        for ln in fx.split("--out\n", 1)[1].split("--err", 1)[0].splitlines()
        if ln.startswith("{")
    ]
    got = [e for e in (SM.map_line(ln, rules) for ln in lines) if e]
    assert [e.event for e in got] == ["started", "tool", "settled"], got
    first_id = re.search(r'"tool_use", "name": "terminal", "tool_call_id": "([^"]+)"', fx).group(1)
    assert got[1].fields == {"name": "terminal", "id": first_id}  # the id is the fixture's own
    assert got[2].fields["tokens"] == 20548 and got[2].fields["text"] == "/probe/w3"


def test_a_max_turns_stop_settles_with_its_exit_code(tmp_path):
    rules, _ = _rules(tmp_path)
    fx = json.loads((PROBE.parent / "lan" / "m5-max-turns-bound.json").read_text())["stdout"]
    last = [ln for ln in fx.splitlines() if ln.startswith('{"type": "result"')][-1]
    ev = SM.map_line(last, rules)
    assert ev.event == "settled" and ev.fields["exit_code"] == 1


def test_no_rule_invents_what_was_not_probed(tmp_path):
    """Only the probed events are mapped (started, tool, settled, error); the file says, dated, which
    provider the success path was probed on."""
    rules, _ = _rules(tmp_path)
    assert {r.emit for r in rules} <= {"started", "tool", "settled", "error"}
    text = (paths.package_dir() / "templates" / "streams.d" / "hermes.toml").read_text()
    assert (
        "NOT MAPPED" in text and "2026-11-24" in text and "v0.23.3" in text and "DeepSeek" in text
    )


def test_the_descriptor_lists_the_unverified_stream_events():
    h = HR.get("hermes")
    assert any("stream" in u and "provider" in u for u in h.verified.unverified)


def test_a_project_file_overrides_the_packaged_one(tmp_path):
    d = tmp_path / Config().lanes.stream_rules_dir
    d.mkdir(parents=True)
    (d / "hermes.toml").write_text(
        '[[rule]]\nemit = "error"\nwhen = { path = "type", equals = "boom" }\nfields = {}\n'
    )
    rules, note = _rules(tmp_path)
    assert [r.emit for r in rules] == ["error"] and "packaged" not in note


def test_a_harness_with_no_packaged_file_and_no_project_file_still_has_none(tmp_path):
    rules, note = _rules(tmp_path, "gemini")  # claude, codex and hermes ship their own
    assert rules == () and "none" in note


def test_the_packaged_lookup_names_the_file_and_refuses_a_bad_id():
    assert ST.packaged_path("hermes").name == "hermes.toml" and ST.packaged_path("hermes").is_file()
    assert ST.packaged_path("../x") is None and ST.packaged_path("nonesuch") is None


def test_every_packaged_file_parses_and_names_a_shipped_harness():
    shipped = {h.id for h in HR.load()}
    files = sorted((paths.package_dir() / "templates" / "streams.d").glob("*.toml"))
    assert files
    for f in files:
        assert f.stem in shipped, f"{f.name} names no shipped harness"
        assert SM.parse_rules(ST.read(f).get("rule", [])), f.name


@pytest.mark.parametrize("bad", ["", "a/b", "..", "x y"])
def test_a_bad_harness_id_has_no_packaged_file(bad):
    assert ST.packaged_path(bad) is None


def test_an_mcp_tool_call_maps_to_a_tool_event_named_with_the_double_underscore_prefix(tmp_path):
    """HR-probes-mcp (2026-11-25): the stub's call in a real one-shot."""
    rules, _ = _rules(tmp_path)
    fx = json.loads((PROBE.parent / "mcp" / "q2-oneshot-toolset-flag-call.json").read_text())[
        "stdout"
    ]
    lines = [ln for ln in fx.splitlines() if ln.startswith("{")]
    names = [
        e.fields["name"]
        for e in (SM.map_line(ln, rules) for ln in lines)
        if e and e.event == "tool"
    ]
    assert names[-1] == "mcp__stub__echo"


# -- a turn end that carries no text of its own (B87e0cab8a5) --------------------------------------

_CODEX_TURN = (
    '{"type":"thread.started","thread_id":"t-1"}',
    '{"type":"turn.started"}',
    '{"type":"item.completed","item":{"id":"i0","type":"agent_message","text":"looking"}}',
    '{"type":"item.started","item":{"id":"i1","type":"command_execution","status":"in_progress"}}',
    '{"type":"item.completed","item":{"id":"i2","type":"agent_message","text":"the answer"}}',
    '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2}}',
)


def test_a_codex_turn_settles_with_its_last_agent_message(tmp_path):
    """`turn.completed` has no text; the result readers take it from `settled`."""
    rules, _ = _rules(tmp_path, "codex")
    got = list(SM.map_stream(_CODEX_TURN, rules))
    assert [e.event for e in got] == ["started", "progress", "tool", "progress", "usage", "settled"]
    assert got[-1].fields["text"] == "the answer"
    assert got[-1].fields["input_tokens"] == 3 and "text" not in got[-2].fields


def test_a_turn_without_a_message_takes_none_from_the_turn_before(tmp_path):
    rules, _ = _rules(tmp_path, "codex")
    second = '{"type":"turn.completed","usage":{"input_tokens":1}}'
    got = list(SM.map_stream((*_CODEX_TURN, second), rules))
    assert got[-1].event == "settled" and "text" not in got[-1].fields


def test_a_failed_turn_drops_the_held_text(tmp_path):
    rules, _ = _rules(tmp_path, "codex")
    lines = (
        _CODEX_TURN[2],
        '{"type":"turn.failed","error":{"message":"boom"}}',
        _CODEX_TURN[-1],
    )
    got = list(SM.map_stream(lines, rules))
    assert [e.event for e in got] == ["progress", "error", "usage", "settled"]
    assert "text" not in got[-1].fields


def test_a_spawned_codex_lane_reports_its_final_message(tmp_path):
    """The generic lane reader, end to end: a child prints the recorded shapes."""
    rules, _ = _rules(tmp_path, "codex")
    child = tmp_path / "fake_codex.py"  # braces in an argv element would read as a placeholder
    child.write_text(f"print({chr(10).join(_CODEX_TURN)!r})\n")
    spec = LaunchSpec(
        name="cx",
        argv=(sys.executable, str(child)),
        cwd=str(tmp_path),
        env={"PATH": "PATH"},
        stream_rules=rules,
    )
    lane = LH.ProcessHeadless()
    handle = lane.start(spec)
    assert not hasattr(handle, "ok"), handle
    try:
        events = list(lane.events(handle, idle_s=30))
    finally:
        lane.stop(handle)
    text, why = RES.final_message({"event": e.event, "fields": e.fields} for e in events)
    assert (text, why) == ("the answer", "")


@pytest.mark.parametrize(
    "rule",
    [
        {"emit": "progress", "carry": {"text": "progress"}},
        {"emit": "settled", "carry": {"text": "nonsense"}},
        {"emit": "settled", "carry": {"Bad Name": "progress"}},
        {"emit": "settled", "carry": "progress"},
    ],
)
def test_a_bad_carry_is_refused(rule):
    with pytest.raises(EngineError):
        SM.parse_rules([{"when": {"path": "type", "equals": "x"}, **rule}])


def test_a_field_carried_from_settled_does_not_outlive_its_turn():
    """A turn end is forgotten whole, the turn-end event's own fields included."""
    rules = SM.parse_rules(
        [{"when": {"path": "type", "equals": "done"}, "emit": "settled",
          "fields": {"text": "text"}, "carry": {"text": "settled"}}]
    )  # fmt: skip
    got = list(SM.map_stream(('{"type":"done","text":"old"}', '{"type":"done"}'), rules))
    assert "text" not in got[1].fields


@pytest.mark.parametrize("read", ["mapped", "headless lane"])
def test_a_dropped_overlong_line_leaves_no_older_message_as_the_answer(tmp_path, read):
    """The line that was too long to read may have been the answer: none is better than stale."""
    rules, _ = _rules(tmp_path, "codex")
    huge = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "x" * 70_000}}
    )
    lines = (_CODEX_TURN[2], huge, _CODEX_TURN[-1])
    if read == "mapped":
        got = list(SM.map_stream(lines, rules))
    else:
        (tmp_path / "lines").write_text("\n".join(lines) + "\n")
        child = tmp_path / "fake_codex.py"
        child.write_text(f"print(open({str(tmp_path / 'lines')!r}).read(), end='')\n")
        spec = LaunchSpec(
            name="cx",
            argv=(sys.executable, str(child)),
            cwd=str(tmp_path),
            env={"PATH": "PATH"},
            stream_rules=rules,
        )
        lane = LH.ProcessHeadless()
        handle = lane.start(spec)
        try:
            got = list(lane.events(handle, idle_s=30))
        finally:
            lane.stop(handle)
    assert got[-1].event == "settled" and "text" not in got[-1].fields
