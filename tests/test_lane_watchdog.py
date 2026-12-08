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


# --- B-kilo-lane-idle-timeout-during-long-gates: a live gate run is activity, not silence ---


def _run_watchdog(wd, clock_t, busy, ticks):
    """Drive ``W.run`` on a fake clock: the fake ``done.wait`` advances time one tick per call."""
    stops: list[str] = []

    class Done:
        n = 0

        def wait(self, every_s):
            self.n += 1
            clock_t[0] += every_s
            return self.n > ticks

    W.run(wd, lambda: clock_t[0], stops.append, Done(), every_s=10.0, busy=busy)
    return stops


def test_a_busy_lane_is_not_idle_while_its_run_holds():
    wd = W.Watchdog(idle_s=60, wall_s=0, start=0.0)
    t = [0.0]
    assert _run_watchdog(wd, t, lambda: True, ticks=100) == []  # 1000 s of silence, never stopped


def test_silence_counts_again_once_the_run_ends():
    wd = W.Watchdog(idle_s=60, wall_s=0, start=0.0)
    t = [0.0]
    state = {"busy": True}

    def busy():
        if t[0] >= 500:
            state["busy"] = False
        return state["busy"]

    stops = _run_watchdog(wd, t, busy, ticks=100)
    assert stops == ["idle"]
    assert (
        560 <= t[0] <= 570
    )  # the bound restarted from the run's end (500), not the last idle probe


def test_the_wall_bound_is_not_lifted_by_a_busy_lane():
    wd = W.Watchdog(idle_s=60, wall_s=300, start=0.0)
    t = [0.0]
    assert _run_watchdog(wd, t, lambda: True, ticks=100) == ["wall"]


def test_item_busy_follows_a_live_registered_run_within_its_expected_duration(tmp_path):
    from ddflow.services.gates import running as RUN

    m = RUN.mark_started(tmp_path, "it", "ci", "sha", expected_s=3600)
    assert m is not None
    now = [__import__("time").time()]
    probe = W.item_busy(tmp_path, "it", lambda: now[0])
    assert probe() is True
    now[0] += 7200  # past its expected duration: no longer work in flight
    assert probe() is False
    assert W.item_busy(tmp_path, "", lambda: now[0])() is False
    RUN.clear_started(m)
    now[0] -= 7200
    assert probe() is False


def test_a_run_with_no_expected_duration_is_not_busy(tmp_path):
    from ddflow.services.gates import running as RUN

    m = RUN.mark_started(tmp_path, "it", "ci", "sha")
    assert W.item_busy(tmp_path, "it", __import__("time").time)() is False
    RUN.clear_started(m)


def test_review_expected_s_skips_a_malformed_budget_not_the_others(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.api.review import gate as G

    monkeypatch.setattr(
        G.RV,
        "load_reviewers",
        lambda repo: [
            NS(total_budget_s=3600),
            NS(total_budget_s=None),
            NS(total_budget_s="x"),
            NS(total_budget_s=600),
        ],
    )
    assert G._review_expected_s(tmp_path) == 4200
    monkeypatch.setattr(
        G.RV,
        "load_reviewers",
        lambda repo: [NS(total_budget_s=float("inf")), NS(total_budget_s=600), object()],
    )
    assert G._review_expected_s(tmp_path) == 600
    monkeypatch.setattr(G.RV, "load_reviewers", lambda repo: None)
    assert G._review_expected_s(tmp_path) == 0

    def boom(repo):
        raise ValueError("unparsable reviewer config")

    monkeypatch.setattr(G.RV, "load_reviewers", boom)
    assert G._review_expected_s(tmp_path) == 0
