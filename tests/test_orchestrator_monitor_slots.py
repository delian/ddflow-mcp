"""The orchestrator monitor's slot admission: recovery and fills share parallel slots, globs and resources (Bd43790a326)."""

from __future__ import annotations

import shlex
import time
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli
from test_orchestrator_monitor import (
    _committed_paused_worktree,
    _init_repo,
    _own_recovery_lanes,
    _request_paused_approval,
)

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog
from ddflow.services import leases as LEASES
from ddflow.services.dispatch import nudge as N
from ddflow.services.dispatch.plan import Start as LaunchStart
from ddflow.services.dispatch.plan import fill as launch_fill
from ddflow.services.orchestrator import (
    monitor,
)
from ddflow.surfaces.mcp import Server


def test_b92_recovery_waits_instead_of_exceeding_an_occupied_slot(repo, monkeypatch):
    """Roborev 5362: a recovery claim needs the same free-slot admission as other work."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")[0] == 0
    for item, filename in (("BUSY", "b.py"), ("STALL", "s.py")):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", filename)[0] == 0
        code, out, err = run_cli(repo, "claim", item, agent="controller")
        assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "STALL", reason="fixture crash")

    out = dispatch(repo, agent="controller", briefs=False)

    assert out.data["free"] == 0
    row = next(row for row in out.data["actions"] if row["item"] == "STALL")
    assert row["state"] != "actionable"
    assert "agent_action" not in row
    assert row["next_call"]["mcp"]["tool"] == "ddflow_dispatch"
    assert "claim STALL" not in row["next_call"]["cli"]


def _assert_deferred_recovery_lifecycle(repo: Path, recovery: list[dict]):
    # Deferred admission re-evaluates instead of claiming or claiming to wait.
    code, out, err = run_cli(repo, *shlex.split(recovery[0]["next_call"]["cli"])[1:])
    assert code == 0, out + err
    before = sum(
        e.kind == "lease.acquired" and e.subject == "STALL-B" for e in EventLog(repo).read_all()
    )
    deferred = dispatch(repo, agent="controller", item="STALL-B", briefs=False).data["actions"][0]
    assert deferred["state"] != "actionable"
    call = deferred["next_call"]["mcp"]
    reply = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": call["tool"], "arguments": call["arguments"]},
        }
    )["result"]
    assert not reply.get("isError"), reply
    after = sum(
        e.kind == "lease.acquired" and e.subject == "STALL-B" for e in EventLog(repo).read_all()
    )
    assert after == before
    assert run_cli(repo, "release", "STALL-A", agent="controller")[0] == 0
    admitted = dispatch(repo, agent="controller", item="STALL-B", briefs=False).data["actions"][0]
    assert admitted["state"] == "actionable" and admitted["verb"] == "recover"


def test_b92_two_recoveries_share_one_free_slot(repo, monkeypatch):
    """Roborev 5372: starts and recovery claims must allocate the same free slot."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "2")[0] == 0
    for item in ("BUSY", "STALL-A", "STALL-B"):
        assert run_cli(repo, "task", "add", item, "--title", item)[0] == 0
        code, out, err = run_cli(repo, "claim", item, agent="controller")
        assert code == 0, out + err
    for item in ("STALL-A", "STALL-B"):
        LEASES.expire(EventLog(repo, "tester"), item, reason="fixture crash")
    assert run_cli(repo, "task", "add", "OTHER", "--title", "independent")[0] == 0
    real_fill = launch_fill

    def legacy_start(*args, **kwargs):
        starts, world = real_fill(*args, **kwargs)
        return [*list(starts), LaunchStart("OTHER", "controller")], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", legacy_start)

    out = dispatch(repo, agent="controller", briefs=False)
    recovery = [row for row in out.data["actions"] if row["item"].startswith("STALL")]

    assert out.data["free"] == 1
    assert out.data["starts"] == []
    assert len(recovery) == 2 and recovery[0]["state"] == "actionable"
    assert recovery[1]["state"] == "operator_unavailable"
    assert recovery[1]["next_call"]["mcp"]["tool"] == "ddflow_dispatch"
    assert "agent_action" not in recovery[1]

    _assert_deferred_recovery_lifecycle(repo, recovery)


def test_b92_monitor_does_not_duplicate_recovery_when_admission_revisits_interrupted(
    repo, monkeypatch
):
    """Roborev 5398: one interrupted item has one autonomous route per monitor pass."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert (
        run_cli(repo, "task", "add", "W", "--title", "interrupted", "--globs", "paths/w.py")[0] == 0
    )
    code, out, err = run_cli(repo, "claim", "W", agent="foreign-lane")
    assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "W", reason="fixture crash")
    real_plan = monitor.__globals__["plan"]

    def revisiting_plan(state, *args, **kwargs):
        real_plan(state, *args, **kwargs)
        return SimpleNamespace(ready=(state.items["W"],), bugs=())

    monkeypatch.setattr("ddflow.services.orchestrator.plan", revisiting_plan)

    actions = dispatch(repo, agent="controller", briefs=False).data["actions"]

    assert [row["verb"] for row in actions if row["item"] == "W"] == ["recover"]


def test_b92_overlapping_recovery_globs_are_serialized(repo, monkeypatch):
    """Roborev 5385: recovery shares the claim/plan glob-admission predicate."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "3")[0] == 0
    for item in ("A", "B"):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", "shared/a.py")[0] == 0
        code, out, err = run_cli(repo, "claim", item, agent="peer-" + item)
        assert code == 0, out + err
        LEASES.expire(EventLog(repo, "tester"), item, reason="fixture crash")
    assert (
        run_cli(repo, "task", "add", "OTHER", "--title", "other", "--globs", "b2/test.txt")[0] == 0
    )

    out = dispatch(repo, agent="controller", briefs=False)
    by_item = {row["item"]: row for row in out.data["actions"]}

    assert by_item["A"]["state"] == "actionable"
    assert by_item["B"]["state"] == "operator_unavailable"
    assert by_item["OTHER"]["state"] == "actionable"
    assert by_item["B"]["next_call"]["mcp"]["tool"] == "ddflow_dispatch"
    assert by_item["OTHER"]["next_call"]["mcp"]["tool"] == "ddflow_claim"


def test_b92_recovery_respects_ordinary_vs_reserved_slots(repo, monkeypatch):
    """Roborev 5385: only reserved-eligible work may take the remaining reserved share."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "2")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.reserved_slots", "1")[0] == 0
    assert run_cli(repo, "task", "add", "BUSY", "--title", "busy")[0] == 0
    code, out, err = run_cli(repo, "claim", "BUSY", agent="controller")
    assert code == 0, out + err
    for item, tags in (("ORD", None), ("RES", "ddflow-gap")):
        cmd = ["task", "add", item, "--title", item]
        if tags:
            cmd += ["--tags", tags]
        assert run_cli(repo, *cmd)[0] == 0
        code, out, err = run_cli(repo, "claim", item, agent="controller")
        assert code == 0, out + err
        LEASES.expire(EventLog(repo, "tester"), item, reason="fixture crash")

    out = dispatch(repo, agent="controller", briefs=False)
    by_item = {row["item"]: row for row in out.data["actions"]}

    assert by_item["ORD"]["state"] == "operator_unavailable"
    assert by_item["ORD"]["next_call"]["mcp"]["tool"] == "ddflow_dispatch"
    assert by_item["RES"]["state"] == "actionable"


def test_b92_live_resource_shortfall_blocks_recovery_under_both_policies(repo, monkeypatch):
    """Roborev 5386: physical resources are admission, regardless of readiness display policy."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    for key, value in (
        ("schedule.resources", '["gpu=2"]'),
        ("schedule.parallel", "fixed"),
        ("schedule.max_parallel_tasks", "2"),
    ):
        assert run_cli(repo, "config", "--set", key, value)[0] == 0
    for item, holder in (("STALL", "controller"), ("HOLDER", "peer")):
        assert run_cli(repo, "task", "add", item, "--title", item, "--resources", "gpu:1")[0] == 0
        code, out, err = run_cli(repo, "claim", item, "--no-worktree", agent=holder)
        assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "STALL", reason="fixture crash")
    assert run_cli(repo, "config", "--set", "schedule.resources", '["gpu=1"]')[0] == 0

    for policy in ("deps_and_lease", "deps_only"):
        assert run_cli(repo, "config", "--set", "schedule.ready_policy", policy)[0] == 0
        row = next(
            row
            for row in dispatch(repo, agent="controller", briefs=False).data["actions"]
            if row["item"] == "STALL"
        )
        assert row["state"] == "operator_unavailable"
        assert row["next_call"]["mcp"]["tool"] == "ddflow_dispatch"


def test_b92_reserved_claims_clamp_ordinary_share(repo, monkeypatch):
    """Roborev 5388: two reserved recoveries cannot leave ordinary work a third slot."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "2")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.reserved_slots", "1")[0] == 0
    for item in ("A", "B"):
        assert run_cli(repo, "task", "add", item, "--title", item, "--tags", "ddflow-gap")[0] == 0
        code, out, err = run_cli(repo, "claim", item, agent="controller")
        assert code == 0, out + err
        LEASES.expire(EventLog(repo, "tester"), item, reason="fixture crash")
    assert run_cli(repo, "task", "add", "OTHER", "--title", "ordinary")[0] == 0

    out = dispatch(repo, agent="controller", briefs=False)
    by_item = {row["item"]: row for row in out.data["actions"]}

    assert sum(row["state"] == "actionable" for row in by_item.values()) == 2
    assert by_item["A"]["state"] == "actionable"
    assert by_item["B"]["state"] == "actionable"
    other = by_item.get("OTHER")
    assert other is None or other["state"] == "operator_unavailable"
    if other is not None:
        assert other["next_call"]["mcp"]["tool"] == "ddflow_dispatch"


def test_b92_same_pass_recovery_resources_are_allocated(repo, monkeypatch):
    """Roborev 5386: earlier admitted resource claims spend the same-pass capacity."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.resources", '["gpu=1"]')[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "3")[0] == 0
    for item in ("A", "B"):
        assert run_cli(repo, "task", "add", item, "--title", item, "--resources", "gpu:1")[0] == 0
        code, out, err = run_cli(repo, "claim", item, "--no-worktree", agent="controller")
        assert code == 0, out + err
        LEASES.expire(EventLog(repo, "tester"), item, reason="fixture crash")
    assert run_cli(repo, "task", "add", "OTHER", "--title", "no GPU")[0] == 0

    out = dispatch(repo, agent="controller", briefs=False)
    by_item = {row["item"]: row for row in out.data["actions"]}

    assert by_item["A"]["state"] == "actionable"
    assert by_item["B"]["state"] == "operator_unavailable"
    assert by_item["OTHER"]["state"] == "actionable"


def test_b92_merged_completion_is_not_blocked_by_live_globs(repo):
    """Roborev 5387: recording landed completion claims no new files or resources."""
    _init_repo(repo)
    assert (
        run_cli(repo, "task", "add", "MERGED", "--title", "merged", "--globs", "shared/a.py")[0]
        == 0
    )
    EventLog(repo).append("worktree.merged", "MERGED", {"sha": "a1b2c3d4e5f67890abcdef12"})
    assert run_cli(repo, "task", "add", "BUSY", "--title", "busy", "--globs", "shared/a.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "BUSY", agent="peer")
    assert code == 0, out + err

    out = dispatch(repo, agent="controller", briefs=False)
    row = next(row for row in out.data["actions"] if row["item"] == "MERGED")

    assert row["verb"] == "complete" and row["state"] == "actionable"
    assert row["next_call"]["mcp"]["tool"] == "ddflow_complete"


def test_b92_no_worktree_recovery_uses_a_free_flight_slot(repo, monkeypatch):
    """Roborev 5363: tree exhaustion does not block an item that takes no worktree."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "3")[0] == 0
    assert run_cli(repo, "config", "--set", "worktree.max_parallel", "1")[0] == 0
    assert run_cli(repo, "task", "add", "BUSY", "--title", "busy", "--globs", "b.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "BUSY", agent="controller")
    assert code == 0, out + err
    assert (
        run_cli(repo, "task", "add", "LIGHT", "--title", "research", "--tags", "no-worktree")[0]
        == 0
    )
    code, out, err = run_cli(repo, "claim", "LIGHT", agent="controller")
    assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "LIGHT", reason="fixture crash")

    out = dispatch(repo, agent="controller", briefs=False)

    assert out.data["free"] == 0
    row = next(row for row in out.data["actions"] if row["item"] == "LIGHT")
    assert row["state"] == "actionable"
    assert row["next_call"]["mcp"]["tool"] == "ddflow_claim"
    assert row["next_call"]["mcp"]["arguments"]["id"] == "LIGHT"


def test_b92_pending_question_withholds_its_raw_start_but_stays_exact(repo, monkeypatch):
    """Roborev 5352: an approval question must not come with an autonomous same-item start."""
    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    real_fill = launch_fill

    def legacy_start(*args, **kwargs):
        starts, world = real_fill(*args, **kwargs)
        return [*list(starts), LaunchStart("PAUSED", "controller")], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", legacy_start)
    out = dispatch(repo, agent="controller", item="PAUSED", briefs=False)

    row = out.data["actions"][0]
    assert row["verb"] == "approve-relay" and row["state"] == "waiting_operator"
    assert row["approval"]["id"] and row["approval"]["digest"]
    assert out.data["starts"] == []
    text, _ = N.decide(out.data, {}, CLOCK.wall())
    assert "question PAUSED" in text and "start: PAUSED" not in text


def test_b92_item_scoped_lower_priority_fill_is_not_cut_by_unrelated_work(repo):
    """Roborev 5358: scope precedes the cap; admission holds never create a global pre-cut."""
    _init_repo(repo)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")[0] == 0
    assert run_cli(repo, "task", "add", "HIGH", "--title", "high", "--priority", "1")[0] == 0
    assert run_cli(repo, "task", "add", "LOW", "--title", "scoped", "--priority", "9")[0] == 0

    out = dispatch(repo, agent="controller", item="LOW", briefs=False)

    row = out.data["actions"][0]
    assert row["verb"] == "refill" and row["item"] == "LOW"
    assert row["state"] == "actionable"


def test_b92_zero_resume_cap_withholds_start_without_prior_acquisition(repo, monkeypatch):
    """Roborev 5352: zero is the configured cap itself, not an empty-history default."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "config", "--set", "dispatch.resume_per_lane_h", "0")[0] == 0
    assert run_cli(repo, "config", "--set", "dispatch.actions_max", "2")[0] == 0
    real_fill = launch_fill

    def legacy_start(*args, **kwargs):
        starts, world = real_fill(*args, **kwargs)
        return [*list(starts), LaunchStart("PAUSED", "controller")], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", legacy_start)
    out = dispatch(repo, agent="controller", item="PAUSED", briefs=False)

    row = out.data["actions"][0]
    assert row["verb"] == "resume" and row["attempt_budget"] == 0
    assert row["state"] == "operator_unavailable"
    assert out.data["starts"] == []


def test_b92_waiter_reserved_item_is_not_an_actionable_fill(repo):
    """Roborev 5352: dispatch monitor and launch use the same reserved-ready admission set."""
    from ddflow.services import waits as WT

    _init_repo(repo)
    assert run_cli(repo, "config", "--set", "lease.waiter_reservation_s", "600")[0] == 0
    assert run_cli(repo, "task", "add", "W", "--title", "reserved", "--priority", "1")[0] == 0
    assert run_cli(repo, "task", "add", "Z", "--title", "independent", "--priority", "9")[0] == 0
    WT.register(
        repo,
        WT.Waiter(
            agent="waiter",
            item="W",
            waiting_on=["HOT"],
            since=time.time() - 60,
            until=time.time() + 600,
        ),
    )

    out = dispatch(repo, agent="controller", briefs=False)

    by_item = {row["item"]: row for row in out.data["actions"]}
    assert by_item["Z"]["verb"] == "refill" and by_item["Z"]["state"] == "actionable"
    assert "W" not in by_item


def test_b92_pending_question_does_not_consume_an_independent_scheduling_slot(repo):
    """Roborev 5381: waiters are not admissions; the free slot still takes independent work."""
    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")[0] == 0
    assert run_cli(repo, "task", "add", "OTHER", "--title", "independent")[0] == 0

    out = dispatch(repo, agent="controller", briefs=False)
    by_item = {row["item"]: row for row in out.data["actions"]}

    assert by_item["OTHER"]["verb"] == "refill"
    assert by_item["OTHER"]["state"] == "actionable"
    assert by_item["PAUSED"]["verb"] == "approve-relay"
    assert by_item["PAUSED"]["state"] == "waiting_operator"


def test_b92_full_parallel_slots_do_not_hide_pending_question(repo):
    """Standards#2: answering a person needs no worktree or schedule slot."""
    _committed_paused_worktree(repo)
    code, out, err = run_cli(repo, "config", "--set", "schedule.parallel", "fixed")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "config", "--set", "worktree.max_parallel", "1")
    assert code == 0, out + err
    assert run_cli(repo, "task", "add", "BUSY", "--title", "busy", "--globs", "b.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "BUSY", agent="other-lane")
    assert code == 0, out + err
    _request_paused_approval(repo)

    out = dispatch(repo, agent="controller", briefs=False)

    assert out.data["free"] == 0
    assert any(r["verb"] == "approve-relay" and r["item"] == "PAUSED" for r in out.data["actions"])
