"""HR-lane-driver: a ddflow-side idle and wall timeout for a launched lane.

Hermes retries a 429 inside itself (10 minutes a time) and prints nothing meanwhile, so the agent's own
stream cannot be trusted to end: the supervisor stops a lane that has been silent for ``[lanes].run_idle_s``
or has run for ``[lanes].run_wall_s`` and records class ``idle_timeout``. The verdict is a pure function of
two timestamps; nothing here starts a process except the end-to-end case, which runs the FAKE agent."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until
from test_spawn_run import _cfg, _clean_env, _wrapper, proj, run, spawn  # noqa: F401  (fixtures and helpers)

from ddflow.services.lanes import watchdog as W

# ruff: noqa: F811


def test_a_lane_that_is_neither_silent_nor_old_has_no_verdict():
    wd = W.Watchdog(idle_s=60, wall_s=600, start=1000.0)
    assert wd.verdict(1030.0) == ""


def test_silence_past_the_idle_bound_is_idle_and_an_event_resets_it():
    wd = W.Watchdog(idle_s=60, wall_s=0, start=1000.0)
    assert wd.verdict(1061.0) == "idle"
    wd.touch(1061.0)
    assert wd.verdict(1100.0) == ""  # an event ten seconds ago: not idle
    assert wd.verdict(1122.0) == "idle"


def test_the_wall_bound_ignores_events():
    wd = W.Watchdog(idle_s=60, wall_s=300, start=1000.0)
    wd.touch(1299.0)
    assert wd.verdict(1299.5) == ""
    assert wd.verdict(1301.0) == "wall"  # chatty but too long: still stopped


@pytest.mark.parametrize(("idle", "wall"), [(0, 0)])
def test_zero_turns_a_bound_off(idle, wall):
    wd = W.Watchdog(idle_s=idle, wall_s=wall, start=0.0)
    assert wd.verdict(10**9) == ""


def test_the_detail_names_which_bound_fired():
    assert "silent" in W.detail("idle", 60) and "60" in W.detail("idle", 60)
    assert "ran" in W.detail("wall", 300) and "300" in W.detail("wall", 300)


def test_a_silent_lane_is_stopped_and_recorded_idle_timeout(proj, tmp_path):
    """The fake agent prints its recording then hangs silently: past run_idle_s the supervisor stops it
    and the end record says idle_timeout (before this item the lane ran until someone killed it)."""
    _wrapper(tmp_path, hang=True)
    _cfg(proj, "lanes", run_idle_s=3, stop_grace_s=1)
    c, got, raw = run(proj)
    assert c == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(90))
    classes = []
    for f in (proj / ".ddflow" / "events").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            e = json.loads(ln)
            if e["kind"] == "lane.ended" and e["data"].get("lane") == lane:
                classes.append((e["data"]["class"], e["data"].get("detail", "")))
    assert [c for c, _ in classes] == ["idle_timeout"], classes
    assert "silent" in classes[0][1]
