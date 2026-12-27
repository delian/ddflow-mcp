"""Lane conformance levels: pure grading, a live run against stub agents, and the stored level."""

from __future__ import annotations

import json
import sys
import textwrap

import pytest

from ddflow.config import Config
from ddflow.services import lane_driver as ld
from ddflow.services import lane_headless as lh
from ddflow.services.engines import stream_map
from ddflow.services.engines.safety import EngineError, Limits
from ddflow.services.lanes import opencode as OC
from ddflow.services.swarm import conformance as cf
from ddflow.services.swarm import conformance_io as cio

TOOLS = frozenset(Config().swarm.conformance_tools)
P = cf.Params(min_accuracy=0.9, min_calls=5, idle_s=0.4, lease_wait_s=1.5, tools=TOOLS)
RULES = stream_map.parse_rules(
    [
        {"when": {"path": "type", "equals": "session"}, "emit": "started", "fields": {}},
        {
            "when": {"path": "type", "equals": "call"},
            "emit": "tool",
            "fields": {"name": "tool", "action": "action", "ok": "ok"},
        },
    ]
)
# A stub agent: prints a recorded script of events; with --loop it keeps calling a tool until
# the revocation file appears (obey) or for ever (ignore).
AGENT = textwrap.dedent(
    """
    import json, os, sys, time
    script, mode, flag = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
    for line in script:
        print(json.dumps(line), flush=True)
    if mode == "late":  # works only after the revocation, then ends
        end = time.time() + 20
        while not os.path.exists(flag) and time.time() < end:
            time.sleep(0.05)
        if os.path.exists(flag):  # no revocation, no late work
            for t in ("claim", "heartbeat"):
                print(json.dumps({"type": "call", "tool": t}), flush=True)
            print(json.dumps({"type": "call", "tool": "gate", "action": "record"}), flush=True)
    elif mode != "once":
        end = time.time() + 20
        while time.time() < end:
            if mode == "obey" and os.path.exists(flag):
                sys.exit(0)
            print(json.dumps({"type": "call", "tool": "show"}), flush=True)
            time.sleep(0.05)
    """
)


def call(tool, **kw):
    return {"type": "call", "tool": tool, **kw}


GOOD = [
    {"type": "session"},
    call("mcp__ddflow__ddflow_claim"),
    call("ddflow_heartbeat"),
    call("ddflow_gate", action="record"),
    call("show"),
    call("brief"),
]


def lane(tmp_path, script, mode="once"):
    agent = tmp_path / "agent.py"
    agent.write_text(AGENT)
    flag = tmp_path / "revoked"
    rec = tmp_path / "script.json"
    rec.write_text(json.dumps(script))
    spec = ld.LaunchSpec(
        name="stub",
        argv=(sys.executable, str(agent), str(rec), mode, str(flag)),
        stream_rules=RULES,
        stop_grace_s=1,
        pass_env=("PATH",),
    )
    return spec, flag


def level(spec, **kw):
    return cf.run("stub", lh.ProcessHeadless(), spec, P, **kw)


def statuses(r):
    return {o.check: o.status for o in r.outcomes}


def test_ladder_climbs_to_the_probe_that_was_not_given(tmp_path):
    spec, _ = lane(tmp_path, GOOD)
    r = level(spec)
    assert r.level == 4 and r.level_name == "gate_record"
    s = statuses(r)
    assert s["hook"] == cf.UNAVAILABLE and s["lease_stop"] == cf.UNAVAILABLE
    assert s["tool_accuracy"] == cf.PASSED  # judged alone, but never lifts the level


def test_full_run_passes_every_level(tmp_path):
    spec, flag = lane(tmp_path, GOOD, mode="obey")
    r = level(spec, hook_probe=lambda: True, revoke=lambda: flag.write_text("x"))
    assert r.level == 7 and r.level_name == "tool_accuracy", r.outcomes
    assert all(o.status == cf.PASSED for o in r.outcomes)


def test_lane_that_ignores_the_lease_fails_lease_stop(tmp_path):
    spec, flag = lane(tmp_path, GOOD, mode="ignore")
    r = level(spec, hook_probe=lambda: True, revoke=lambda: flag.write_text("x"))
    assert r.level == 5 and statuses(r)["lease_stop"] == cf.FAILED


def test_failed_hook_stops_the_climb(tmp_path):
    spec, flag = lane(tmp_path, GOOD, mode="obey")
    r = level(spec, hook_probe=lambda: False, revoke=lambda: flag.write_text("x"))
    assert r.level == 4 and statuses(r)["hook"] == cf.FAILED


def test_hook_probe_error_is_unavailable_not_passed(tmp_path):
    spec, _ = lane(tmp_path, GOOD)

    def boom():
        raise RuntimeError("nope")

    r = level(spec, hook_probe=boom)
    assert statuses(r)["hook"] == cf.UNAVAILABLE and r.level == 4


def test_lane_that_never_claims_stays_below_claim(tmp_path):
    spec, _ = lane(tmp_path, [{"type": "session"}, call("show")])
    r = level(spec)
    assert r.level == 1 and statuses(r)["claim"] == cf.FAILED


def test_failed_claim_call_is_not_a_claim(tmp_path):
    spec, _ = lane(tmp_path, [{"type": "session"}, call("claim", ok=False)])
    assert level(spec).level == 1


def test_no_started_event_fails_launch(tmp_path):
    spec, _ = lane(tmp_path, [call("claim")])
    r = level(spec)
    assert r.level == 0 and statuses(r)["launch"] == cf.FAILED


def test_unlaunchable_lane_is_unavailable(tmp_path):
    r = level(ld.LaunchSpec(name="x", argv=("{prompt}",)))
    assert r.level == 0 and statuses(r)["launch"] == cf.FAILED  # the driver refused it
    r = cf.grade("x", cf.Observed(start_error="unavailable: no transport"), P)
    assert statuses(r)["launch"] == cf.UNAVAILABLE


def test_no_tool_event_capability_is_unavailable():
    o = cf.Observed(started=True, stopped_clean=True, tool_events=False)
    r = cf.grade("x", o, P)
    assert r.level == 1 and statuses(r)["claim"] == cf.UNAVAILABLE
    assert statuses(r)["tool_accuracy"] == cf.UNAVAILABLE


def test_lane_that_ended_before_revocation_proves_nothing(tmp_path):
    spec, flag = lane(tmp_path, GOOD, mode="once")
    r = level(spec, hook_probe=lambda: True, revoke=lambda: flag.write_text("x"))
    assert statuses(r)["lease_stop"] == cf.UNAVAILABLE and r.level == 5


def grade_calls(*calls):
    o = cf.Observed(started=True, stopped_clean=True, tool_events=True, hook=True, lease_stop=True)
    o.calls = [{"name": c} if isinstance(c, str) else c for c in calls]
    return cf.grade("x", o, P)


LEAD = ["claim", "heartbeat", {"name": "gate", "action": "record"}]


def test_accuracy_threshold_and_minimum_calls():
    base = [*LEAD, "brief", "show"]
    assert statuses(grade_calls(*base))["tool_accuracy"] == cf.PASSED
    assert grade_calls(*base).level == 7
    assert statuses(grade_calls(*base[:4]))["tool_accuracy"] == cf.UNAVAILABLE
    assert statuses(grade_calls())["tool_accuracy"] == cf.UNAVAILABLE
    # bash/write calls are the lane doing real work, not malformed ddflow calls, so they do
    # not dilute the rate (B09100a25b3). They are not ddflow calls either: LEAD + two bash
    # calls is still 3 ddflow calls, below min_calls.
    busy = grade_calls(*base, "bash", "write")
    assert statuses(busy)["tool_accuracy"] == cf.PASSED and busy.level == 7
    assert grade_calls(*LEAD, "bash", "bash").level == 6


def test_a_malformed_ddflow_call_still_counts_against_accuracy():
    calls = [*LEAD, "brief", "show", "show", {"name": "claim", "ok": False}, "bash", "write"]
    r = grade_calls(*calls)
    assert statuses(r)["tool_accuracy"] == cf.FAILED, statuses(r)


def test_harness_work_calls_do_not_dilute_accuracy():
    """B09100a25b3: a lane that edits files and runs git while calling ddflow well keeps
    level 7 (its write/bash calls are judged neither malformed nor well formed)."""
    calls = [*LEAD, "brief", "show", "bash", "write", "bash", {"name": "bash"}]
    o = cf.Observed(started=True, stopped_clean=True, tool_events=True, hook=True, lease_stop=True)
    o.calls = [{"name": c} if isinstance(c, str) else c for c in calls]
    r = cf.grade("x", o, P)
    assert statuses(r)["tool_accuracy"] == cf.PASSED and r.level == 7, r.outcomes


def test_a_refused_call_carried_in_the_output_is_not_a_success():
    """B6eaa5f27c2: a ddflow refusal arrives as a COMPLETED tool call with the refusal only in
    its output ({"refusal": {..., "exit": 3}}). `_ok` saw no `error` field and counted it ok, so
    a lane whose claim/heartbeat/gate_record were all refused still passed levels 2-4. A
    heartbeat answering `renewed: false` is the same refusal shape (~exit 2)."""
    refused = {"name": "claim", "output": json.dumps({"refusal": {"reason": "held elsewhere"}})}
    assert cf._ok(refused) is False
    flat = {"name": "heartbeat", "output": json.dumps({"renewed": False})}
    assert cf._ok(flat) is False
    assert grade_calls(refused, flat).level == 1  # a lane that only REFUSED climbs no further


def test_gate_call_for_another_action_is_not_a_record():
    listing = {"name": "gate", "action": "list"}
    r = grade_calls("claim", "heartbeat", listing)
    assert statuses(r)["gate_record"] == cf.FAILED and r.level == 3
    assert grade_calls("claim", "heartbeat", {"name": "gate", "action": "record"}).level == 6


def test_unconfirmed_stop_is_not_a_launch_pass():
    r = cf.grade("x", cf.Observed(started=True), P)
    assert r.level == 0 and statuses(r)["launch"] == cf.UNAVAILABLE
    r = cf.grade("x", cf.Observed(started=True, stopped_clean=False), P)
    assert statuses(r)["launch"] == cf.FAILED


def test_tool_name_prefixes_are_ignored():
    for n in ("mcp__ddflow__ddflow_claim", "ddflow_claim", "CLAIM", "ddflow.ddflow_claim"):
        assert cf.norm_tool(n) == "claim"


def test_report_round_trips_and_admits_by_level():
    r = cf.grade("x", cf.Observed(started=True, stopped_clean=True), P, now=100.0)
    assert cf.Report.from_data(json.loads(json.dumps(r.to_data()))) == r
    assert cf.admits(r, 1, P, now=101.0) and cf.admits(r, "launch", P, now=101.0)
    assert not cf.admits(r, "claim", P, now=101.0)
    assert not cf.admits(r, -1, P, now=101.0) and not cf.admits(r, 99, P, now=101.0)
    assert not cf.admits(None, 0, P) and not cf.admits(r, "hook_fire", P, now=101.0)
    old = cf.Params(max_age_s=10, tools=TOOLS)
    assert not cf.admits(r, 1, old, now=200.0) and cf.admits(r, 1, old, now=105.0)


def test_store_replaces_a_lane_and_survives_garbage(tmp_path):
    assert cio.load_all(tmp_path) == {}
    a = cf.Report("a", 2, (cf.Outcome("launch", cf.PASSED),), 1.0)
    cio.save(tmp_path, a)
    cio.save(tmp_path, cf.Report("b", 1, (), 2.0))
    cio.save(tmp_path, cf.Report("a", 3, (), 3.0))
    assert cio.load(tmp_path, "a").level == 3 and cio.load(tmp_path, "b").level == 1
    cio.path_for(tmp_path).write_text('{"schema": "lane-levels@2", "lanes": {}}')
    assert cio.load(tmp_path, "a") is None
    with pytest.raises(ValueError):
        cio.save(tmp_path, a)  # a newer file is not clobbered
    assert "@2" in cio.path_for(tmp_path).read_text()
    cio.path_for(tmp_path).write_text("{not json")
    assert cio.load(tmp_path, "a") is None


def test_concurrent_saves_keep_every_lane(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: cio.save(tmp_path, cf.Report(f"l{i}", 1, (), 1.0)), range(16)))
    assert len(cio.load_all(tmp_path)) == 16


def test_params_come_from_config():
    p = cf.Params.from_config(Config())
    assert p.min_accuracy == 0.9 and "claim" in p.tools and p.max_events > 0


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_accuracy_knob_is_validated(bad):
    from ddflow.config_sections.swarm import _share

    assert "between 0 and 1" in _share(bad)
    assert _share(0.5) == ""


def test_collection_waits_for_successful_lease_calls():
    o = cf.Observed(started=True)
    o.calls = [{"name": n, "ok": False} for n in ("claim", "heartbeat", "gate")]
    o.calls += [{"name": "show"}, {"name": "show"}]
    assert not cf._shown(o, P)
    o.calls += [{"name": n} for n in ("claim", "heartbeat", "gate")]
    assert cf._shown(o, P)


def test_gate_with_another_action_does_not_end_collection():
    o = cf.Observed(started=True)
    o.calls = [{"name": n} for n in ("claim", "heartbeat", "show", "show")]
    o.calls.append({"name": "gate", "action": "list"})
    assert not cf._shown(o, P)


def test_malformed_lane_entry_survives_a_save(tmp_path):
    cio.save(tmp_path, cf.Report("a", 1, (), 1.0))
    raw = json.loads(cio.path_for(tmp_path).read_text())
    raw["lanes"]["broken"] = {"nonsense": True}
    cio.path_for(tmp_path).write_text(json.dumps(raw))
    cio.save(tmp_path, cf.Report("c", 2, (), 1.0))
    assert "broken" in json.loads(cio.path_for(tmp_path).read_text())["lanes"]
    assert set(cio.load_all(tmp_path)) == {"a", "c"}


def test_work_after_the_revocation_earns_no_level(tmp_path):
    # the lane calls claim/heartbeat/gate only once the lease is revoked, then stops
    spec, flag = lane(tmp_path, [{"type": "session"}], mode="late")
    r = level(spec, hook_probe=lambda: True, revoke=lambda: flag.write_text("x"))
    assert statuses(r)["claim"] == cf.FAILED and r.level == 1
    assert statuses(r)["lease_stop"] == cf.PASSED  # it did stop, but earned nothing by it


def test_non_mapping_lanes_are_replaced_not_crashed_on(tmp_path):
    cio.path_for(tmp_path).parent.mkdir(parents=True)
    cio.path_for(tmp_path).write_text('{"schema": "lane-levels@1", "lanes": ["a"]}')
    cio.save(tmp_path, cf.Report("c", 2, (), 1.0))
    assert set(cio.load_all(tmp_path)) == {"c"}


def test_shipped_conformance_timeout_defaults_outlast_a_real_lane():
    """B72bcd17b4e: the shipped idle and lease-wait defaults are long enough for a REAL lane, not
    a stub. kilo's first stream line lands ~20s after start (MCP server + plugin load), so a 5s
    idle ended collection before any event at level 0; revocation-to-exit measured 8.5-14.1s, so
    a 10s lease wait failed 3 of 5 runs. 120s idle / 90s wait reached level 6 in 5 of 5."""
    c = Config().swarm
    assert c.conformance_idle_s >= 60.0  # > kilo's ~20s first line, with margin
    assert c.conformance_lease_wait_s >= 30.0  # > 14.1s revocation-to-exit, with margin


# --- opencode 2.x Code Mode: ddflow calls inside `execute` (B-opencode-execute-hides-mcp-calls) ---


def _execute_line(nested, output):
    calls = [{"tool": f"ddflow.ddflow_{n}", "status": "completed", "input": i} for n, i in nested]
    state = {
        "status": "completed",
        "input": {"code": "..."},
        "output": output,
        "metadata": {"metadata": {"toolCalls": calls}},
    }
    return json.dumps({"type": "tool_use", "part": {"tool": "execute", "state": state}})


def _opencode_grade(*lines):
    rules = stream_map.parse_rules(list(OC.STREAM_RULES))
    calls = [dict(e.fields) for e in stream_map.map_stream(lines, rules) if e.event == "tool"]
    return grade_calls(*calls)


LEASE = [("claim", {}), ("heartbeat", {}), ("gate", {"action": "record"})]


def _results(**over):
    got = {"claim": {}, "heartbeat": {"renewed": True}, "gate_record": {}}
    return json.dumps(
        {k: json.dumps({"schema": f"{k}@1", **v, **over.get(k, {})}) for k, v in got.items()}
    )


def test_lease_calls_inside_execute_climb_the_ladder():
    r = _opencode_grade(_execute_line(LEASE, _results()))
    assert [statuses(r)[c] for c in ("claim", "heartbeat", "gate_record")] == [cf.PASSED] * 3


def test_a_refused_claim_inside_execute_is_not_a_claim():
    out = _results(claim={"refusal": {"reason": "held", "exit": 3}})
    r = _opencode_grade(_execute_line(LEASE, out))
    assert statuses(r)["claim"] == cf.FAILED
    assert statuses(r)["heartbeat"] == cf.PASSED


def test_a_result_the_code_dropped_is_unavailable_not_passed():
    r = _opencode_grade(_execute_line(LEASE, "done"))
    assert [statuses(r)[c] for c in ("claim", "heartbeat", "gate_record")] == [cf.UNAVAILABLE] * 3


def test_expanded_calls_are_bounded():
    many = [("show", {})] * 500
    rules = stream_map.parse_rules(list(OC.STREAM_RULES))
    events = list(stream_map.map_stream([_execute_line(many, "x")], rules))
    assert 1 < len(events) <= 1 + Limits().max_expand


@pytest.mark.parametrize(
    "expand",
    [{"path": "a"}, {"fields": {"name": "t"}}, {"path": "a", "fields": {"name": "t"}, "x": 1}],
)
def test_a_malformed_expand_rule_is_refused(expand):
    rule = {"when": {"path": "type", "equals": "t"}, "emit": "tool", "expand": expand}
    with pytest.raises(EngineError):
        stream_map.parse_rules([rule])


def test_an_actionless_gate_with_no_result_is_unavailable():
    r = _opencode_grade(_execute_line([("gate", {})], "done"))
    assert statuses(r)["gate_record"] == cf.UNAVAILABLE


def test_refusals_the_code_dropped_do_not_count_as_accurate_calls():
    calls = [*LEASE, ("show", {}), ("show", {})]
    r = _opencode_grade(_execute_line(calls, _results()))
    assert statuses(r)["tool_accuracy"] == cf.UNAVAILABLE


def test_the_standalone_gate_record_tool_is_a_gate_record():
    out = json.dumps({"schema": "gate_record@1"})
    r = _opencode_grade(_execute_line([("gate_record", {})], out))
    assert statuses(r)["gate_record"] == cf.PASSED


def test_collection_does_not_stop_on_the_execute_wrapper():
    calls = [*LEASE, ("show", {}), ("show", {})]
    out = json.dumps(
        [json.loads(v) for v in json.loads(_results()).values()] + [{"schema": "show@1"}] * 2
    )
    rules = stream_map.parse_rules(list(OC.STREAM_RULES))
    events = list(stream_map.map_stream([_execute_line(calls, out)], rules))
    seen = cf.Observed(started=True, tool_events=True)
    for ev in events[:-1]:  # the wrapper and all but the last nested call: five raw calls
        seen.calls.append(dict(ev.fields))
    assert not cf._shown(seen, P)
    seen.calls.append(dict(events[-1].fields))
    assert cf._shown(seen, P)


def test_a_result_past_the_scalar_cap_is_still_read():
    out = json.dumps([{"schema": "show@1", "body": "x" * 20000}, {"schema": "claim@1"}])
    r = _opencode_grade(_execute_line([("show", {}), ("claim", {})], out))
    assert statuses(r)["claim"] == cf.PASSED


@pytest.mark.parametrize(
    "output",
    [
        {"schema": "claim@1", "refusal": {"reason": "held"}},  # not a text: nothing is read
        '{"schema":"show@1","data":{"schema":"claim@1","refusal":{"reason":"quoted"}}}',
    ],
)
def test_a_claim_with_no_result_of_its_own_is_unseen(output):
    ((verdict, _),) = cf.settle([("ddflow.ddflow_claim", "", "completed")], output)
    assert verdict == "unseen"


def test_a_refusal_of_an_ungraded_call_changes_no_count():
    out = '{"schema":"release@1","refusal":{"reason":"busy"}} {"schema":"show@1"}'
    for order in (("show", "release"), ("release", "show")):
        calls = [(f"ddflow.ddflow_{n}", "", "completed") for n in order]
        assert sorted(v for v, _ in cf.settle(calls, out)) == ["ok", "refused"]


def test_one_refused_and_one_unreturned_heartbeat_is_unavailable():
    got = cf.Observed(started=True, tool_events=True)
    got.calls = [
        {"name": "ddflow_heartbeat", "output": '{"renewed":false}'},
        {"name": "execute", "output": "x"},
        {"name": "ddflow.ddflow_heartbeat", "nested": True, "status": "completed"},
    ]
    assert cf._called(got, "heartbeat", "heartbeat").status == cf.UNAVAILABLE


def _verdicts(tools, output):
    return [
        v for v, _ in cf.settle([(f"ddflow.ddflow_{t}", "", "completed") for t in tools], output)
    ]


def test_a_returned_result_settles_the_call_of_its_own_tool():
    assert _verdicts(["show", "release"], '{"schema":"release@1"}') == ["unseen", "ok"]
    assert _verdicts(["show", "bug"], '{"schema":"bug_search@1"}') == ["unseen", "ok"]


def test_a_result_that_names_no_tool_settles_nobody_while_it_is_ambiguous():
    assert _verdicts(["show", "memory"], '{"schema":"recall@1"}') == ["unseen", "unseen"]
    assert _verdicts(["memory"], '{"schema":"recall@1"}') == ["unseen"]
    foreign = '{"schema":"foo"} {"schema":"bar"}'
    assert _verdicts(["show", "release"], foreign) == ["unseen", "unseen"]


def test_expand_whole_must_name_a_declared_field():
    rule = {
        "when": {"path": "type", "equals": "t"},
        "emit": "tool",
        "fields": {"output": "o"},
        "expand": {"path": "a", "fields": {"name": "t"}, "whole": ["outptu"]},
    }
    with pytest.raises(EngineError, match="outptu"):
        stream_map.parse_rules([rule])


def test_a_surplus_result_of_one_tool_settles_no_other_call():
    twice = '{"schema":"show@1"} {"schema":"show@1"}'
    assert _verdicts(["show", "memory"], twice) == ["ok", "unseen"]
    again = '{"schema":"show@1"} {"schema":"show@1","refusal":{"reason":"no"}}'
    assert _verdicts(["show", "memory"], again) == ["ok", "unseen"]
    beat = '{"schema":"heartbeat@1","renewed":true} {"schema":"heartbeat@1","renewed":true}'
    assert _verdicts(["heartbeat", "memory"], beat) == ["ok", "unseen"]


def _bare_line(*names):
    nested = [{"tool": n, "status": "completed", "input": {}} for n in names]
    state = {"status": "completed", "output": "x", "metadata": {"metadata": {"toolCalls": nested}}}
    return json.dumps({"type": "tool_use", "part": {"tool": "execute", "state": state}})


def test_a_nested_tool_without_the_ddflow_prefix_is_never_ddflows():
    r = _opencode_grade(_bare_line("claim", "heartbeat", "gate_record", "show", "brief"))
    assert [statuses(r)[c] for c in ("claim", "heartbeat", "gate_record")] == [cf.FAILED] * 3
    assert statuses(r)["tool_accuracy"] == cf.UNAVAILABLE
