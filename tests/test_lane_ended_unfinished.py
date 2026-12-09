"""B-kilo-lane-ends-turn-with-schedule-wakeup: a lane that exits 0 while its item is still open is
class ``unfinished``, not ``ok``: a headless run does not resume on a wakeup it scheduled, so the
item is stranded. Hand-built statuses and a hand-built State; no agent, no network."""

from __future__ import annotations

from types import SimpleNamespace as NS

from ddflow.api import spawn_supervise as SS
from ddflow.core import eventkinds  # noqa: F401  (import order of the model)
from ddflow.core.records.gates import DONE, OPEN, RUNNING
from ddflow.services.lanes import ended as EN


def _exit0():
    return NS(state="exited", exit_code=0, exit_meaning="", limit="", detail="", events=3)


def test_exit_zero_with_the_item_unfinished_is_not_ok():
    assert EN.classify(_exit0(), signals=["unfinished"]) == EN.UNFINISHED
    assert EN.classify(_exit0()) == EN.OK
    assert EN.classify(_exit0()) == EN.OK


def test_the_supervisor_signal_follows_the_item(monkeypatch, tmp_path):
    monkeypatch.setattr(SS, "_item_open", lambda *a: True)
    assert SS._unfinished_signal(tmp_path, "i", "a") == ("unfinished",)
    monkeypatch.setattr(SS, "_item_open", lambda *a: False)
    assert SS._unfinished_signal(tmp_path, "i", "a") == ()


def test_unfinished_only_replaces_ok_never_a_worse_class():
    crashed = NS(state="exited", exit_code=1, exit_meaning="", limit="", detail="")
    assert EN.classify(crashed, signals=["unfinished"]) == EN.CRASH
    assert EN.classify(_exit0(), signals=["idle_timeout", "unfinished"]) == EN.IDLE_TIMEOUT


def test_the_payload_carries_the_class_and_the_move_says_resume():
    data = EN.build(lane="l", item="i", status=_exit0(), signals=["unfinished"])
    assert data["class"] == "unfinished"
    assert "unfinished" in EN.CLASSES and "unfinished" in EN.MOVES
    assert "spawn resume" in EN.MOVES[EN.UNFINISHED][1]


def _state(item):
    return NS(items={"i": item} if item else {})


def test_item_open_reads_the_fresh_state(monkeypatch, tmp_path):
    def with_item(item):
        monkeypatch.setattr(SS, "_load_fresh", lambda repo, agent="": (None, None, _state(item)))

    work = {"is_work": True}
    with_item(NS(terminal=False, state=RUNNING, **work))
    assert SS._item_open(tmp_path, "i", "a") is True
    with_item(NS(terminal=True, state=DONE, **work))
    assert SS._item_open(tmp_path, "i", "a") is False
    with_item(NS(terminal=False, state=OPEN, is_work=False))  # a phase is a container
    assert SS._item_open(tmp_path, "i", "a") is False
    with_item(None)
    assert SS._item_open(tmp_path, "i", "a") is False
    monkeypatch.setattr(
        SS,
        "_load_fresh",
        lambda repo, agent="": (
            None,
            None,
            NS(items={"other": NS(terminal=False, state=OPEN, is_work=True)}),
        ),
    )
    assert (
        SS._item_open(tmp_path, "i", "a") is False
    )  # another item's state says nothing of this one

    def unreadable(repo, agent=""):
        raise ValueError("truncated")

    monkeypatch.setattr(SS, "_load_fresh", unreadable)
    assert SS._item_open(tmp_path, "i", "a") is True  # unknown is not done
    assert SS._item_open(tmp_path, "", "a") is False  # an item-less lane


# --- end to end: the supervisor's end record, over the fake agent ---

import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until  # noqa: E402
from test_spawn_run import _cfg, _clean_env, _wrapper, proj, run, spawn  # noqa: E402,F401

# ruff: noqa: F811


def test_a_lane_that_exits_zero_over_an_open_item_is_recorded_unfinished(proj, tmp_path):
    """The fake agent runs to its end and exits 0 while X-1 is still open: before the fix the
    supervisor wrote class ok (the Kilo run that scheduled a wakeup and ended its session)."""
    _wrapper(tmp_path, hang=False)
    (tmp_path / "recording.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}) + "\n"
        + json.dumps({"type": "result", "cost": 0.0}) + "\n"
    )  # fmt: skip  # a settled event: without one the end is no_result, which was never ok
    from ddflow.config import Config

    rf = proj / Config().lanes.stream_rules_dir / "claude.toml"
    rf.write_text(rf.read_text().replace('emit = "usage"', 'emit = ["usage", "settled"]'))
    c, got, raw = run(proj)
    assert c == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: spawn(proj, "status", lane)[1]["lane"].get("state") == "ended", scaled(90))
    classes = []
    for f in (proj / ".ddflow" / "events").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            e = json.loads(ln)
            if e["kind"] == "lane.ended" and e["data"].get("lane") == lane:
                classes.append(e["data"]["class"])
    assert classes == ["unfinished"], classes
