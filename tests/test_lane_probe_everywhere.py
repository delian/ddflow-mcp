"""B0c920b6529: every reader of the lane ledger asks whether a process still runs for the item.

A lane that only waits for its gate or its review writes nothing meanwhile. `ddflow lanes` knew
that it works; `dispatch`, `fleet` and three reports called it stopped, and dispatch could offer
its item to a second agent.
"""

from __future__ import annotations

import ast
import contextlib
import importlib
import json
import time
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lane_views as LV
from ddflow.api._base import _load
from ddflow.infra.log import EventLog
from ddflow.services.gates import running
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import states as S
from ddflow.services.ticks import TickCtx

VV = importlib.import_module("ddflow.api.reporting.vigil")

ROOT = Path(__file__).resolve().parents[1]
#: How the readers call it: `LN.build`, and what passes a probe on to it.
READS = {"LN.build", "FL.ledger", "FR.ledger", "fleet_view"}


def _reads() -> list[tuple[str, ast.Call]]:
    found = []
    for path in sorted((ROOT / "ddflow").rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and ast.unparse(n.func) in READS:
                found.append((f"{path.relative_to(ROOT)}:{n.lineno}", n))
    return found


def test_no_reader_of_the_ledger_forgets_the_probe():
    reads = _reads()
    assert len(reads) >= 10, "the readers are called otherwise now: name them in READS"
    missing = [at for at, call in reads if "probe" not in {k.arg for k in call.keywords}]
    assert missing == [], "a lane that waits for its own gate or review is shown stopped there"


@pytest.fixture
def lapsed(repo):
    """A project with a lane whose lease ran out a moment ago, and nothing written since."""
    assert run_cli(repo, "init")[0] == 0
    (repo / ".ddflow" / "config.toml").write_text(
        "[lease]\nttl_s = 1\ngrace_s = 0\nheartbeat_s = 1\n[lanes]\nstale_after_s = 1\n"
    )
    run_cli(repo, "task", "add", "X", "--title", "t", "--globs", "f.py")
    got = run_cli(repo, "claim", "X", "--no-worktree", agent="holder")
    assert got[0] == 0, got
    time.sleep(2.2)
    return repo


def _said(repo) -> dict[str, str]:
    """The state of the lane as each view gives it."""

    def of(rows):
        [state] = [r.get("state") or r["lane_state"] for r in rows if r["name"] == "holder"]
        return state

    pack = importlib.import_module("ddflow.api.handoff_pack").handoff(repo).data["handoff"]
    delta = importlib.import_module("ddflow.api.reporting.delta_sections")
    log, cfg, st = _load(repo, "")
    ctx = delta.DeltaContext(repo, log, cfg, st, time.time(), 0.0)
    live = [r["name"] for r in delta._lanes(ctx).data["live"]]
    return {
        "lanes": of(LV.lanes(repo).data["lanes"]),
        "fleet": of(LV.lanes(repo, view="fleet").data["fleet"]),
        "handoff": of(pack["fleet"]),
        "vigil": of(VV.vigil_snapshot(repo).data["lanes"]),
        "delta": S.WORKING if "holder" in live else "not live",
    }


def _offers(repo) -> list[str]:
    """What dispatch tells another agent to do about the item, in both forms of its answer."""
    data = importlib.import_module("ddflow.api.dispatch").dispatch(repo, agent="boss").data
    rows = [*data["starts"], *data["actions"], *data["moves"]]
    return [str(r) for r in rows if "X" in (r.get("item"),) or r.get("lane") == "holder"]


def _waits(repo, agent: str = "boss", on: tuple = ()) -> str:
    wait = importlib.import_module("ddflow.api.lifecycle.wait").wait
    got = wait(repo, agent=agent, timeout_s=0).data
    assert got["waiting_on"] == list(on), "a caller reads it, not the sentence"
    return "ready" if got["ready"] else "blocked" if got["waitable"] else "hopeless"


def _next(repo) -> list[str]:
    """What `ddflow next` offers another agent."""
    code, out, err = run_cli(repo, "--json", "next", agent="boss")
    assert code in (0, 2), err
    return [r["id"] for r in json.loads(out)["ready"]]


def test_every_view_says_the_same_of_a_lane_that_waits_for_its_gate(lapsed):
    stopped = _said(lapsed)
    assert S.WORKING not in stopped.values(), "nothing runs, and its lease ran out"
    marker = running.mark_started(lapsed, "X", "ci")  # as a gate run or a review does
    try:
        assert set(_said(lapsed).values()) == {S.WORKING}
        assert _offers(lapsed) == [], "its own gate runs: nobody else is to touch the item"
    finally:
        running.clear_started(marker)
    assert _said(lapsed) == stopped
    assert _offers(lapsed), "nothing runs any more: now it is to be recovered"


def test_a_ready_item_whose_gate_still_runs_is_not_offered(repo):
    """Given back while its gate was running: the queue calls it ready, the run is not over."""
    assert run_cli(repo, "init")[0] == 0
    run_cli(repo, "task", "add", "X", "--title", "t", "--globs", "f.py")
    assert _offers(repo), "it is free"
    marker = running.mark_started(repo, "X", "ci")
    try:
        assert _offers(repo) == []
        assert _next(repo) == []
    finally:
        running.clear_started(marker)
    assert _offers(repo) and _next(repo) == ["X"]


def test_waiting_for_anything_waits_for_a_run_that_will_end(repo):
    """It ends by itself: "no release is coming" would send the agent away."""
    assert run_cli(repo, "init")[0] == 0
    run_cli(repo, "task", "add", "X", "--title", "t", "--globs", "f.py")
    marker = running.mark_started(repo, "X", "ci")
    try:
        assert _waits(repo, on=("X",)) == "blocked"
        assert run_cli(repo, "claim", "X", "--no-worktree", agent="boss")[0] == 0, "by name it may"
        run_cli(repo, "release", "X", agent="boss")
    finally:
        running.clear_started(marker)
    assert _waits(repo) == "ready"


def test_a_lapsed_holder_whose_gate_runs_keeps_its_slot(lapsed):
    with (lapsed / ".ddflow" / "config.toml").open("a") as f:
        f.write('[schedule]\nparallel = "fixed"\nmax_parallel_tasks = 1\n')
    run_cli(lapsed, "task", "add", "Y", "--title", "other", "--globs", "g.py")

    assert _next(lapsed) == ["Y"], "the holder is gone: its slot is free"
    marker = running.mark_started(lapsed, "X", "ci")
    try:
        assert _next(lapsed) == [] and _waits(lapsed, on=("X",)) == "blocked"
    finally:
        running.clear_started(marker)
    assert _next(lapsed) == ["Y"]


def test_a_released_item_whose_gate_runs_keeps_its_slot_too(one_slot, monkeypatch):
    """B4d639b880d: no lease is left that could count, only the run."""
    pull = importlib.import_module("ddflow.api.lifecycle.pull")
    dispatch = importlib.import_module("ddflow.api.dispatch").dispatch
    assert run_cli(one_slot, "claim", "X", "--no-worktree", agent="holder")[0] == 0
    marker = running.mark_started(one_slot, "X", "ci")
    try:
        assert run_cli(one_slot, "release", "X", agent="holder")[0] == 0
        assert _next(one_slot) == [], "Y would be a second job beside the one that is allowed"
        assert dispatch(one_slot, agent="boss").data["starts"] == []
        assert pull.next_lane(one_slot, lane="ds").data["item"] == ""
        for agent in ("boss", "holder"):
            assert _waits(one_slot, agent, on=("X",)) == "blocked"
        said = run_cli(one_slot, "wait", "--timeout", "0", agent="boss")
        assert "X (a gate or review of it still runs)" in "".join(map(str, said))
        code, _out, err = run_cli(one_slot, "claim", "X", "--no-worktree", agent="holder")
        assert code == 0, f"by name it may take it back: {err}"
        run_cli(one_slot, "release", "X", agent="holder")
    finally:
        running.clear_started(marker)
    assert len(_next(one_slot)) == 1


def test_the_plan_takes_the_repository_as_text_too(repo):
    """As it did before: callers hand on what they were given."""
    assert run_cli(repo, "init")[0] == 0
    plan = importlib.import_module("ddflow.api.dispatch").dispatch
    assert plan(str(repo), mode="plan").exit == plan(repo, mode="plan").exit


@pytest.fixture
def one_slot(lapsed):
    """The lapsed lane, one slot in all, another item, and a lane template that may be launched."""
    with (lapsed / ".ddflow" / "config.toml").open("a") as f:
        f.write('[schedule]\nparallel = "fixed"\nmax_parallel_tasks = 1\n')
        f.write("[swarm]\nlaunch_enabled = true\n")
    path = lapsed / ".ddflow/local/lane-templates.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[template.ds]\nharness = "kilo"\nroute = "deepseek"\nfamily = "deepseek"\n'
        "trust = 1\nbudget_usd = 1.0\n"
    )
    templates, _ = T.load(path)
    T.approve(EventLog(lapsed, "operator"), templates["ds"])
    run_cli(lapsed, "task", "add", "Y", "--title", "other", "--globs", "g.py")
    return lapsed


def test_the_pull_and_the_launch_tick_count_the_slot_too(one_slot, monkeypatch):
    """They counted the leases again by themselves: the tick would have started a lane on Y."""
    pull = importlib.import_module("ddflow.api.lifecycle.pull")
    started = []
    monkeypatch.setattr(pull.LN, "launch", lambda req: started.append(req.item))
    monkeypatch.setattr(pull, "_lane_worktree", lambda repo, _name: repo / "wt")
    ctx = TickCtx(one_slot, None, None)

    def tick() -> list[str]:
        started.clear()
        with contextlib.suppress(AttributeError):  # the stand-in launch returns no result
            pull._launch_due(ctx)
        return list(started)

    marker = running.mark_started(one_slot, "X", "ci")
    try:
        own = _waits(one_slot, "holder", on=("X",))
        assert own == "blocked", "its own run keeps the slot, and ends"
        run_cli(one_slot, "task", "add", "Z", "--title", "needs a person", "--globs", "z.py")
        assert run_cli(one_slot, "block", "Z", "--reason", "a decision")[0] == 0
        assert _waits(one_slot, "holder", on=("X",)) == "blocked", "whatever else is stuck"
        assert pull.next_lane(one_slot, lane="ds").data["item"] == ""
        assert tick() == []
    finally:
        running.clear_started(marker)
    assert _waits(one_slot, "holder") == "ready"
    assert pull.next_lane(one_slot, lane="ds").data["item"] == "Y"
    assert tick() == ["Y"]


def test_an_own_run_is_worth_waiting_for_when_all_else_needs_a_person(lapsed):
    """Only X, whose run ends by itself, and Z, which no wait brings back."""
    run_cli(lapsed, "task", "add", "Z", "--title", "needs a person", "--globs", "z.py")
    assert run_cli(lapsed, "block", "Z", "--reason", "a decision")[0] == 0
    assert _waits(lapsed, "holder") != "blocked", "no run: nothing here ends by itself"
    marker = running.mark_started(lapsed, "X", "ci")
    try:
        assert _waits(lapsed, "holder", on=("X",)) == "blocked"
    finally:
        running.clear_started(marker)


@pytest.mark.parametrize("marker_is", ["unreadable", "without a start time", "of another host"])
def test_a_marker_that_proves_nothing_counts_while_its_process_lives(repo, marker_is):
    """Its name still says which process: that is not "nothing runs". A host without /proc never
    knows a start time. Of another host nothing can be said from here, as before."""
    assert run_cli(repo, "init")[0] == 0
    run_cli(repo, "task", "add", "X", "--title", "t", "--globs", "f.py")
    marker = running.mark_started(repo, "X", "ci")
    path = Path(marker.path)
    data = json.loads(path.read_text())
    path.write_text(
        {
            "unreadable": "{",
            "without a start time": json.dumps({**data, "pid_start": ""}),
            "of another host": json.dumps({**data, "pid_start": "", "host": "elsewhere"}),
        }[marker_is]
    )
    runs = marker_is != "of another host"
    assert _next(repo) == ([] if runs else ["X"])
    assert (running.running_since(repo)("X") > 0) == runs
    path.rename(path.with_name("ci.running.999999999.json"))
    assert _next(repo) == ["X"], "and that process is gone"
