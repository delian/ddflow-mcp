"""Bd9b99f5fc9: a lane stopped for silence left no record of what it was doing, so a hung model
request could not be told from a long foreground command. The idle stop's end detail now names the
last stream event and its age, the lines no stream rule read since, and the processes under it."""

from __future__ import annotations

import io
import json
import sys
from types import SimpleNamespace

import pytest
from _wait import scaled, wait_until
from test_spawn_run import _cfg, _clean_env, _wrapper, proj, run, spawn  # noqa: F401

from ddflow.adapters import proc as AP
from ddflow.infra import proc as P
from ddflow.services import lane_headless as LH
from ddflow.services.engines import stream_map
from ddflow.services.lane_driver import LaneEvent
from ddflow.services.lanes import watchdog as W


def _ev(event, **fields):
    return LaneEvent(1, "x", event, fields)


def test_a_tool_event_is_named_with_its_tool_and_status_and_never_its_output():
    got = W.label(_ev("tool", name="ddflow_research_add", status="completed", output="SECRET"))
    assert got == "tool ddflow_research_add (completed)"
    assert W.label(_ev("usage", tokens=3)) == "usage"
    long = W.label(_ev("tool", name="a\n" + "b" * 500))
    assert "\n" not in long and len(long) < 100


def test_the_evidence_names_the_last_event_the_unread_lines_and_the_processes():
    wd = W.Watchdog(10, 0, start=0)
    wd.touch(5, "usage")
    wd.touch(50)  # a busy probe is not a stream event
    got = W.pending(wd, 107, 3, ["bash", "pytest"])
    assert "last stream event: usage, 102 s before the stop" in got
    assert "3 stdout line(s) since that no stream rule read" in got
    assert "processes under the lane: bash, pytest" in got


def test_the_evidence_says_what_it_cannot_say():
    wd = W.Watchdog(10, 0, start=0)
    assert "no stream event since the start" in W.pending(wd, 20, 0, [])
    assert "processes under the lane: none" in W.pending(wd, 20, 0, [])
    assert "processes under the lane: not readable here" in W.pending(wd, 20, 0, None)


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_descendants_are_named_at_any_depth_and_bounded(tmp_path):
    ready = tmp_path / "ready"
    child = f"import pathlib, time; pathlib.Path({str(ready)!r}).touch(); time.sleep(60)"
    top = P.spawn_stdio(
        ["sh", "-c", f'sh -c \'"{sys.executable}" -c "$0"; true\' "$0"; true', child], text=True
    )
    try:
        wait_until(ready.exists, scaled(30))
        names = AP.descendant_names(top.pid, limit=8)
        assert len(names) == 2 and names[0] == "sh" and names[1].startswith("python")
        assert AP.descendant_names(top.pid, limit=1) == ["sh", "+1 more"]
    finally:
        P.kill_group(top)
    assert AP.descendant_names(top.pid, limit=8, procfs=tmp_path / "none") is None


def test_an_idle_stop_records_the_evidence(proj, tmp_path):  # noqa: F811
    _wrapper(tmp_path, hang=True)
    _cfg(proj, "lanes", run_idle_s=3, stop_grace_s=1)
    c, got, raw = run(proj)
    assert c == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(90))
    details = [
        e["data"].get("detail", "")
        for f in (proj / ".ddflow" / "events").glob("*.jsonl")
        for e in map(json.loads, f.read_text().splitlines())
        if e["kind"] == "lane.ended" and e["data"].get("lane") == lane
    ]
    assert len(details) == 1
    assert "silent" in details[0] and "last stream event: " in details[0]
    assert "processes under the lane: " in details[0]


def test_descendants_are_read_from_the_procfs_given(tmp_path):
    for pid, name, parent in ((100, "agent", 1), (200, "child", 100), (300, "other", 1)):
        (tmp_path / str(pid)).mkdir()
        fields = " ".join(["S", str(parent), *["0"] * 20])
        (tmp_path / str(pid) / "stat").write_text(f"{pid} ({name}) {fields}")
    assert AP.descendant_names(100, limit=8, procfs=tmp_path) == ["child"]


def test_unread_lines_are_counted_in_stream_order_not_when_the_event_is_consumed():
    """The reader runs ahead of the supervisor: a line after an event is still "since that event"
    however late the event is consumed, and the next event starts the count again."""
    rules = stream_map.parse_rules(
        [{"when": {"path": "type", "equals": "step"}, "emit": "usage", "fields": {}}]
    )
    spec = SimpleNamespace(name="x", stream_rules=rules, event_buffer=10)
    for text, unread in (('{"type":"step"}\nnoise\n{"type":"other"}\n', 2),
                         ('noise\n{"type":"step"}\n', 0)):  # fmt: skip
        popen = SimpleNamespace(stdout=io.StringIO(text))
        h = LH._Run("x", spec, popen, frozenset())
        LH._read_stdout(h)
        assert h.unread == unread
