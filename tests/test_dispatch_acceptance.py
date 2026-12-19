"""Replay a fake master's proposal, steering, and integration loop in a local repository."""

from __future__ import annotations

import json
import shlex
import sys
import tomllib
from pathlib import Path

import pytest
from conftest import append_config, pass_pipeline, write_config
from test_flow import AUTHOR
from test_merge_queue import _git, proj  # noqa: F401

from ddflow import api
from ddflow.adapters import proc
from ddflow.adapters.clock import DEFAULT
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import dispatch as dispatch_api
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.dispatch import nudge
from ddflow.services.dispatch.supervise import supervise
from ddflow.services.lanes import launch
from ddflow.services.lanes.launch_template import Template
from ddflow.services.swarm.dispatch import LaneFacts, LaneSource

MASTER = "fake-master"
PHASE = "P-acceptance"
LANES = ("worker-a", "worker-b", "worker-c")


def _ok(outcome):
    assert outcome.exit == 0, (outcome.reason, outcome.data)
    return outcome.data


def _configure(repo, *pairs):
    error, _ = write_config(repo, list(pairs))
    assert not error


def _unit_tests_gate_config(executable):
    command = json.dumps(shlex.join((executable, "check.py")), ensure_ascii=False).replace(
        "\x7f", "\\u007F"
    )
    return f"[gate.unit_tests]\ncommand = {command}\n"


def _fake_fleet(monkeypatch):
    templates = {
        name: Template(name=name, harness="fixture", route="local", family="fixture")
        for name in LANES
    }

    def source(_repo, cfg, state, name, now):
        live = state.active_leases(now, cfg.lease.grace_s)
        return LaneSource(
            template=templates[name],
            facts=LaneFacts(model="fixture-model", vendor="fixture"),
            trust_declared=True,
            approved=True,
            live=sum(lease.holder == name for lease in live.values()),
        )

    monkeypatch.setattr(dispatch_api.T, "load", lambda _path: (templates, {}))
    monkeypatch.setattr(dispatch_api, "_lane_source", source)

    def unexpected_launch(_request):
        raise AssertionError("PROPOSE dispatch started a harness")

    monkeypatch.setattr(launch, "launch", unexpected_launch)


def _workload(repo):
    _ok(api.phase_add(repo, PHASE, title="Dispatcher acceptance", agent=MASTER))
    tasks = [
        ("FIX", 1, "bug", "", ""),
        ("SHARED-A", 60, "", "", "src/shared.py"),
        ("SHARED-B", 55, "", "", "src/shared.py"),
        ("STOPPED", 50, "", "", ""),
    ]
    tasks.extend(
        (
            f"NEXT-{n}",
            10,
            "bug" if n % 2 else "",
            "SHARED-A,SHARED-B" if n == 1 else f"NEXT-{n - 1}",
            "",
        )
        for n in range(1, 9)
    )
    for item, priority, tags, need, overlap in tasks:
        paths = [f"knobs/{item.lower()}.txt", "pin.txt"]
        if overlap:
            paths.append(overlap)
        _ok(
            api.task_add(
                repo,
                item,
                title=f"Build {item}",
                parent=PHASE,
                needs=need,
                globs=",".join(paths),
                tags=tags,
                priority=priority,
                agent=MASTER,
            )
        )
    return [item for item, *_ in tasks]


class FakeMaster:
    def __init__(self, repo):
        self.repo = repo
        self.log = EventLog(repo, MASTER)
        self.clock = FakeClock(wall=DEFAULT.wall())
        self.trees: dict[str, tuple[str, Path]] = {}
        self.started: list[str] = []

    def plan(self, *, since=""):
        before = tuple(self.log.read_all())
        plan = _ok(
            dispatch_api.dispatch(
                self.repo,
                mode="plan",
                phase=PHASE,
                agent=MASTER,
                now=self.clock.wall(),
                briefs=False,
                since=since,
            )
        )
        assert tuple(self.log.read_all()) == before
        return plan

    def start(self, item, lane):
        claim = _ok(api.claim(self.repo, item, agent=lane, called_from=self.repo))
        self.trees[item] = lane, self.repo / claim["worktree"]
        self.started.append(item)

    def follow_starts(self, plan):
        for start in plan["starts"]:
            self.start(start["item"], start["lane"])

    def prepare(self, item):
        _, tree = self.trees[item]
        (tree / "knobs" / f"{item.lower()}.txt").write_text(f"{item.lower()}\n", encoding="utf-8")
        proc.run([sys.executable, "gen.py"], cwd=tree, check=True)
        _git(tree, "add", "-A")
        _git(tree, "commit", "-qm", f"Fake worker completed {item}")
        pass_pipeline(self.repo, item, omit=("ci", "merge"))

    def enqueue(self, item):
        lane, _ = self.trees[item]
        _ok(api.queue_add(self.repo, item, agent=lane))

    def park(self, item, reason):
        lane, _ = self.trees[item]
        _ok(
            api.lanes(
                self.repo, view="park", lane=item, reason=reason, restore="item:FIX", agent=lane
            )
        )

    def resume(self, instruction):
        lane, tree = self.trees[instruction.item]
        assert instruction.lane == lane
        self.start(instruction.item, lane)
        assert self.trees[instruction.item] == (lane, tree)

    def supervision(self, *, stopped=(), landings=()):
        return supervise(
            self.repo,
            fold(self.log.read_all()),
            Config.load(self.repo),
            self.clock.wall(),
            stopped_lanes=set(stopped),
            landings=landings,
        )

    def land_head(self):
        order = self.supervision().merge_order
        assert order
        before = len(self.log.read_all())
        processed = _ok(api.queue_run(self.repo, max_batch=1, unit_tests=True, agent=MASTER))[
            "processed"
        ]
        assert [record["item"] for record in processed] == [order[0]]
        events = self.log.read_all()[before:]
        landed = self.supervision(landings=events).tick_after
        assert landed is not None and landed.subject == order[0]
        self.clock.advance(1)
        completed = [
            action
            for action in self.plan()["actions"]
            if action["verb"] == "complete" and action["item"] == landed.subject
        ]
        (completion,) = completed
        assert completion["state"] == "actionable" and completion["owner"] == MASTER
        if any(
            event.kind == "merge.reconciled" and event.subject == landed.subject for event in events
        ):
            # The affected-test guard requires evidence on the actual reconciled landing.
            _ok(api.gate_run(self.repo, landed.subject, "unit_tests", agent=MASTER))
        _ok(api.complete(self.repo, completion["item"], agent=MASTER, model=AUTHOR))
        return landed


def _fill_initial_slots(master):
    first = master.plan()
    first_ids = [row["item"] for row in first["starts"]]
    assert first_ids[0] == "FIX" and len(first_ids) == 3
    assert "STOPPED" in first_ids
    shared = {"SHARED-A", "SHARED-B"}
    (holder,) = shared.intersection(first_ids)
    (waiter,) = shared - {holder}
    hint, cursor = nudge.decide(first, {}, master.clock.wall(), cooldown_s=1)
    assert f"start: {', '.join(first_ids)}" in hint
    assert nudge.decide(first, cursor, master.clock.wall(), cooldown_s=1)[0] == ""
    master.follow_starts(first)
    assert not master.plan()["starts"]
    return holder, waiter


def _restore_parked_work(master, holder, waiter):
    stopped_lane, _ = master.trees["STOPPED"]
    stalled_lane, _ = master.trees[holder]
    master.park("STOPPED", "Fake worker stopped before it could finish")

    _configure(master.repo, ("schedule.max_parallel_tasks", "1"))
    assert ("YIELD", stalled_lane) in {
        (move["verb"], move["lane"]) for move in master.plan()["moves"]
    }
    master.prepare(holder)
    master.park(holder, "Yielded the stalled worker; preserve its committed work")
    assert not master.supervision(stopped=(stopped_lane, stalled_lane)).resumes
    master.prepare("FIX")
    master.enqueue("FIX")
    first_landing = master.land_head()
    assert first_landing.subject == "FIX"

    _configure(master.repo, ("schedule.max_parallel_tasks", "3"))
    resumes = {
        resume.item: resume
        for resume in master.supervision(
            stopped=(stopped_lane, stalled_lane), landings=(first_landing,)
        ).resumes
    }
    assert set(resumes) == {"STOPPED", holder}
    master.resume(resumes[holder])
    waiting = master.plan()
    assert waiter not in {start["item"] for start in waiting["starts"]}
    idle_lane, _ = master.trees["FIX"]
    (stall,) = [
        move
        for move in waiting["moves"]
        if move["verb"] == "NUDGE" and move["lane"] == idle_lane and waiter in move["text"]
    ]
    master.log.append("session.note", MASTER, {"text": stall["text"], "source": "dispatch"})
    master.enqueue(holder)

    master.resume(resumes["STOPPED"])
    master.prepare("STOPPED")
    master.enqueue("STOPPED")
    assert master.supervision().merge_order == (holder, "STOPPED")


def _assert_completed(master, expected, holder, waiter):
    assert not master.plan()["starts"]
    assert not master.supervision().merge_order
    events = master.log.read_all()
    state = fold(events)
    assert {item for item in expected if state.items[item].state == "done"} == set(expected)
    order = [
        "FIX",
        holder,
        "STOPPED",
        waiter,
        *(f"NEXT-{n}" for n in range(1, 9)),
    ]
    assert [event.subject for event in events if event.kind == "worktree.merged"] == order
    assert [event.subject for event in events if event.kind == "item.completed"] == order
    assert any(
        event.kind == "merge.reconciled" and "pin.txt" in event.data.get("files", [])
        for event in events
    )
    assert master.started.count("STOPPED") == master.started.count(holder) == 2
    assert set(master.started) == set(expected)
    assert len(master.started) == len(expected) + 2
    proc.run([sys.executable, "gen.py", "--check"], cwd=master.repo, check=True)
    assert "13 knobs" in (master.repo / "pin.txt").read_text(encoding="utf-8")


def test_unit_tests_gate_toml_preserves_portable_interpreter_paths():
    paths = (
        r"C:\Python313\python.exe",
        "/tmp/o'brien/python",
        "/tmp/🐍/python",
        "/tmp/\x7f/python",
    )
    for executable in paths:
        config = tomllib.loads(_unit_tests_gate_config(executable))
        assert config["gate"]["unit_tests"]["command"] == shlex.join((executable, "check.py"))


@pytest.mark.timeout(1800)
def test_fake_master_drains_twelve_proposed_items_and_integrates_their_pins(proj, monkeypatch):  # noqa: F811
    _configure(
        proj,
        ("schedule.parallel", "fixed"),
        ("schedule.max_parallel_tasks", "3"),
        ("lease.shared_globs", '["pin.txt"]'),
        ("worktree.auto_sync", "false"),
        # Twelve fresh launches exercise the chain; the dedicated circuit tests own the cap.
        ("dispatch.launches_per_h", "16"),
        ("gates.unit_tests_scope", "full"),
    )
    error, _ = append_config(proj, _unit_tests_gate_config(sys.executable))
    assert not error
    _fake_fleet(monkeypatch)
    expected = _workload(proj)
    master = FakeMaster(proj)

    holder, waiter = _fill_initial_slots(master)
    _restore_parked_work(master, holder, waiter)
    for _ in expected[1:]:
        master.land_head()
        plan = master.plan()
        master.follow_starts(plan)
        for start in plan["starts"]:
            master.prepare(start["item"])
            master.enqueue(start["item"])
    _assert_completed(master, expected, holder, waiter)
    settled = master.plan()
    next_tick = master.plan(since=settled["fingerprint"])
    assert settled["fingerprint"] == next_tick["fingerprint"]
    assert settled["tick_id"] == next_tick["tick_id"]
    assert next_tick["unchanged"] is True
    assert next_tick["actions"] == []
