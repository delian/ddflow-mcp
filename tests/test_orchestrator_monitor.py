"""The orchestrator's native monitor: what a wave should do next (Bd43790a326).

`fill_order` (B4e2a112a97) answered *which ready item to claim next*. The loop around
it — resume an interrupted item, record a merged one, fill the next ready — was still
prose in the orchestrator prompt while the harness cron did the coordination. The
monitor is that loop's answer as a pure, testable function: one ordered action list,
so the coordinator is a derivation, not a comment (and no daemon: the trigger that
calls it stays pluggable, decision D-sched-no-daemon-r2).

The actions, most valuable first:

  1. ``recover``  -- an INTERRUPTED item (RUNNING with no live lease): resume it, so a
     crash's uncommitted work is salvaged before anything starts from scratch;
  2. ``complete`` -- an item that merged but was never completed: record it;
  3. ``fill``     -- a ready item in `fill_order` order, one claim each.

Refill is advised here and performed by the control session (D-autodrive-answers).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from conftest import append_config, run_cli

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api.dispatch import _bounded_action_rows, _foreign_recovery_blocks, dispatch
from ddflow.config import Config
from ddflow.core.clock import epoch
from ddflow.core.model import fold
from ddflow.core.schedule import plan
from ddflow.infra.log import EventLog
from ddflow.services import leases as LEASES
from ddflow.services.ask import engine as ASK
from ddflow.services.dispatch import nudge as N
from ddflow.services.dispatch.plan import Start as LaunchStart
from ddflow.services.dispatch.plan import fill as launch_fill
from ddflow.services.orchestrator import (
    Act,
    action_row,
    continuation_row,
    monitor,
    remaining_resume_attempts,
)
from ddflow.surfaces.mcp import Server


def _task(log, tid, *, parent, priority, tags=(), globs=None):
    log.append(
        "task.added",
        tid,
        {
            "parent": parent,
            "priority": priority,
            "tags": list(tags),
            "globs": globs if globs is not None else [f"{tid}/*"],
        },
    )


def _state(log):
    """One of each thing the monitor sees: interrupted, merged-not-completed, ready."""
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "FEAT", parent="P1", priority=5)  # generic ready
    _task(log, "FIXBUG", parent="P1", priority=60, tags=["bugfix"])  # ready, a bug fix
    _task(log, "MERGE", parent="P1", priority=70)  # merged, never completed
    _task(log, "STALL", parent="P1", priority=50)  # interrupted: RUNNING, no lease
    log.append("item.started", "STALL", {})
    log.append("worktree.merged", "MERGE", {"sha": "a1b2c3d4e5f67890abcdef12"})
    return fold(log.read_all())


def test_monitor_recovers_then_completes_then_fills(log, cfg):
    st = _state(log)
    acts = monitor(cfg, st)
    assert [(a.verb, a.item) for a in acts] == [
        ("recover", "STALL"),
        ("complete", "MERGE"),
        ("fill", "FIXBUG"),
        ("fill", "FEAT"),
    ]


def test_monitor_recover_names_the_reason(log, cfg):
    st = _state(log)
    (first,) = [a for a in monitor(cfg, st) if a.item == "STALL"]
    assert first.verb == "recover"
    assert "no live lease" in first.why


def test_b92_autonomous_recover_claims_and_revalidates_the_preserved_work(log, cfg):
    """A controller action must reach acquisition, not repeat plan/apply without progress."""
    st = _state(log)
    (act,) = [a for a in monitor(cfg, st) if a.item == "STALL"]

    row = action_row(cfg, act, owner="controller", now=100.0)

    assert row["next_call"]["cli"] == "ddflow claim STALL --agent controller"
    assert row["next_call"]["mcp"] == {
        "tool": "ddflow_claim",
        "arguments": {"id": "STALL", "as_agent": "controller"},
    }
    assert row["agent_action"]["call"]["tool"] == "ddflow_claim"


def test_b92_foreign_expired_lease_uses_its_executable_measured_adoption(repo):
    """The emitted CLI adopts the clean foreign lease under the advertised controller."""
    _init_repo(repo)
    assert run_cli(repo, "task", "add", "STALL", "--title", "crashed", "--globs", "b.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "STALL", agent="foreign-lane")
    assert code == 0, out + err
    log = EventLog(repo, "tester")
    LEASES.expire(log, "STALL", reason="fixture crash")

    row = dispatch(repo, agent="controller", item="STALL", briefs=False).data["actions"][0]
    cli = row["next_call"]["cli"]
    assert row["verb"] == "recover" and "--adopt" in cli
    assert "--agent controller" in cli and f"--repo {repo}" in cli
    code, out, err = run_cli(repo, *shlex.split(cli)[1:])
    assert code == 0, out + err

    events = EventLog(repo).read_all()
    assert fold(events).items["STALL"].lease.holder == "controller"
    assert remaining_resume_attempts(events, Config.load(repo), CLOCK.wall())["STALL"] == 1


def test_b92_dirty_recovery_block_outranks_capacity_metadata(cfg):
    """Critic#12: blocker kind must agree with the retained unsafe-recovery route."""
    row = action_row(
        cfg,
        Act("recover", "STALL", holder="peer"),
        owner="controller",
        now=100.0,
        recovery_block="unsafe dirty worktree",
        capacity_blocked=True,
    )
    assert row["state"] == "operator_unavailable"
    assert row["blocker"]["kind"] == "queue_action"
    assert row["blocker"]["detail"] == "unsafe dirty worktree"
    assert "--approval request" in row["next_call"]["cli"]
    assert row["next_call"]["mcp"]["tool"] == "ddflow_claim"


def test_b92_same_holder_report_policy_gets_an_approval_route(cfg):
    """Roborev 5370: a plain same-holder claim is not actionable when report mode forbids it."""
    cfg.lease.resume_own = False
    cfg.lease.reclaim_policy = "report"

    row = action_row(
        cfg, Act("recover", "STALL", holder="controller"), owner="controller", now=100.0
    )

    assert row["state"] == "operator_unavailable"
    assert "--approval request" in row["next_call"]["cli"]
    assert row["next_call"]["cli"].split()[:3] == ["ddflow", "claim", "STALL"]
    assert "agent_action" not in row


def test_b92_item_id_is_one_safe_argv_element_in_every_cli_branch(cfg):
    """Roborev 5377: accepted queue text must never become shell syntax in a next_call."""
    item_id = "X; printf injected; #"
    for verb, prefix, capacity in (
        ("recover", ["ddflow", "claim"], False),
        ("resume", ["ddflow", "claim"], False),
        ("fill", ["ddflow", "dispatch", "--item"], True),
        ("complete", ["ddflow", "complete"], False),
    ):
        row = action_row(
            cfg,
            Act(verb, item_id),
            owner="controller",
            now=100.0,
            capacity_blocked=capacity,
        )
        args = shlex.split(row["next_call"]["cli"])
        assert args[: len(prefix) + 1] == [*prefix, item_id]


def test_b92_item_repo_text_never_replaces_the_actual_target(cfg):
    """Roborev 5384: quoted item content cannot masquerade as the actual target-option."""
    row = action_row(
        cfg,
        Act("fill", "X --repo Y"),
        owner="controller",
        now=100.0,
        repo="/a/target checkout",
    )

    args = shlex.split(row["next_call"]["cli"])
    assert args[2] == "X --repo Y"
    assert args[-4:] == ["--agent", "controller", "--repo", "/a/target checkout"]


def test_b92_foreign_expired_lease_adopts_via_the_exact_mcp_payload(repo):
    """Critic#6 refutation: adopt is a declared boolean and the real MCP route executes it."""
    _init_repo(repo)
    assert run_cli(repo, "task", "add", "STALL", "--title", "crashed", "--globs", "b.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "STALL", agent="foreign-lane")
    assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "STALL", reason="fixture crash")

    call = dispatch(repo, agent="controller", item="STALL", briefs=False).data["actions"][0][
        "next_call"
    ]["mcp"]
    reply = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": call["tool"], "arguments": call["arguments"]},
        }
    )["result"]

    assert not reply.get("isError"), reply
    assert fold(EventLog(repo).read_all()).items["STALL"].lease.holder == "controller"


def test_b92_unmarked_ttl_lapsed_adoption_spends_resume_budget(repo):
    """Roborev 5314: wall-clock expiry needs no marker to bind the next recovery attempt."""
    _init_repo(repo)
    assert run_cli(repo, "config", "--set", "lease.ttl_s", "1")[0] == 0
    assert run_cli(repo, "config", "--set", "lease.grace_s", "0")[0] == 0
    assert run_cli(repo, "task", "add", "STALL", "--title", "crashed", "--globs", "b.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "STALL", agent="foreign-lane")
    assert code == 0, out + err
    time.sleep(1.5)  # no LEASES.expire: the lease lapses by its TTL alone

    row = dispatch(repo, agent="controller", item="STALL", briefs=False).data["actions"][0]
    cli = row["next_call"]["cli"]
    assert row["verb"] == "recover" and "--adopt" in cli
    code, out, err = run_cli(repo, *shlex.split(cli)[1:])
    assert code == 0, out + err
    assert not any(e.kind == "lease.expired" for e in EventLog(repo).read_all())

    events = EventLog(repo).read_all()
    assert fold(events).items["STALL"].lease.holder == "controller"
    assert remaining_resume_attempts(events, Config.load(repo), CLOCK.wall())["STALL"] == 1


def test_b92_dirty_foreign_lapsed_lease_is_manual_not_an_adopt_loop(repo, monkeypatch):
    """Roborev 5324: an unusable adoption must not starve independent work every pass."""
    _init_repo(repo)
    assert run_cli(repo, "config", "--set", "lease.ttl_s", "1")[0] == 0
    assert run_cli(repo, "config", "--set", "lease.grace_s", "0")[0] == 0
    assert run_cli(repo, "config", "--set", "dispatch.actions_max", "1")[0] == 0
    assert run_cli(repo, "task", "add", "STALL", "--title", "crashed", "--globs", "b.py")[0] == 0
    assert run_cli(repo, "task", "add", "OTHER", "--title", "independent")[0] == 0
    code, out, err = run_cli(repo, "--json", "claim", "STALL", agent="foreign-lane")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "dirty.py").write_text("unsaved = True\n")
    time.sleep(1.5)
    views = []
    real_scan = LEASES.scan

    def bounded_scan(*args, **kwargs):
        views.append(kwargs.get("view"))
        return real_scan(*args, **kwargs)

    monkeypatch.setattr("ddflow.api.dispatch.L.scan", bounded_scan)

    actions = dispatch(repo, agent="controller", briefs=False).data["actions"]
    by_item = {row["item"]: row for row in actions}

    assert views == [True]
    stalled = by_item["STALL"]
    assert stalled["state"] == "operator_unavailable"
    assert stalled["attempt_budget"] == 0
    assert "--adopt" not in stalled["next_call"]["cli"]
    assert "approval request" in stalled["next_call"]["cli"]
    assert "uncommitted" in stalled["question"]
    assert by_item["OTHER"]["verb"] == "fill"
    assert by_item["OTHER"]["state"] == "actionable"


def test_b92_foreign_safety_does_not_downgrade_controller_owned_recovery(cfg, monkeypatch):
    """RD#11: only the monitored foreign recover actions need an adoption safety block."""
    records = [
        SimpleNamespace(
            item=item,
            kind="expired_lease",
            holder=holder,
            salvageable=True,
            dirty_files=1,
        )
        for item, holder in (("STALL", "foreign-lane"), ("OWN", "controller"))
    ]

    def measured(*_args, **kwargs):
        assert kwargs["view"] is True
        return records

    monkeypatch.setattr(LEASES, "scan", measured)
    monitored = [
        Act("recover", "STALL", holder="foreign-lane"),
        Act("recover", "OWN", holder="controller"),
    ]

    blocks = _foreign_recovery_blocks(
        object(), cfg, Path("unused"), object(), monitored, "controller", 100.0
    )

    assert set(blocks) == {"STALL"}
    assert "uncommitted" in blocks["STALL"]


def test_monitor_complete_keeps_the_merged_sha(log, cfg):
    st = _state(log)
    (rec,) = [a for a in monitor(cfg, st) if a.item == "MERGE"]
    assert rec.verb == "complete"
    assert "a1b2c3d4e5f6" in rec.why


def test_monitor_fill_offers_the_bug_before_the_generic_item(log, cfg):
    """Ready fills reuse `fill_order`: the bug fix leads the generic feature."""
    st = _state(log)
    fills = [a.item for a in monitor(cfg, st) if a.verb == "fill"]
    assert fills == ["FIXBUG", "FEAT"]


def test_merged_interrupted_item_is_completed_not_recovered(log, cfg):
    """A merged item is landed work: it is `complete`, never `recover`, even when it was
    started and never finished (roborev: recover is salvage, and a merged item has none).
    """
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "MIXED", parent="P1", priority=10)
    log.append("item.started", "MIXED", {})
    log.append("worktree.merged", "MIXED", {"sha": "a1b2c3d4e5f67890abcdef12"})
    st = fold(log.read_all())
    verbs = [(a.verb, a.item) for a in monitor(cfg, st)]
    assert ("recover", "MIXED") not in verbs
    assert ("complete", "MIXED") in verbs


def test_recover_orders_same_tier_items_by_priority(log, cfg):
    """Within a tier the actions are in value order (lower priority runs sooner), not
    insertion order."""
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "P90", parent="P1", priority=90)  # inserted first: would lead insertion order
    _task(log, "P10", parent="P1", priority=10)  # lower number runs sooner
    log.append("item.started", "P90", {})
    log.append("item.started", "P10", {})
    st = fold(log.read_all())
    recovers = [a.item for a in monitor(cfg, st) if a.verb == "recover"]
    assert recovers == ["P10", "P90"]


def test_b92_clean_paused_work_is_a_resume_not_a_raw_fill(log, cfg):
    """B92d56a6af6: the pause's committed checkpoint must become continuation, not a new fill."""
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "PAUSED", parent="P1", priority=1)
    log.append(
        "item.paused",
        "PAUSED",
        {
            "note": "committed checkpoint; next: finish the remaining gates",
            "sha": "a1b2c3d4e5f67890abcdef12",
            "branch": "ddflow/PAUSED",
            "worktree": ".ddflow/worktrees/PAUSED",
            "uncommitted": 0,
        },
    )
    st = fold(log.read_all())

    assert "PAUSED" in [i.id for i in plan(st, cfg).ready]  # the raw-ready repro precondition
    (action,) = [a for a in monitor(cfg, st) if a.item == "PAUSED"]

    assert action.verb == "resume"


def _init_repo(repo: Path) -> None:
    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", ".ddflow"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.com",
            "commit",
            "-qm",
            "adopt ddflow",
        ],
        check=True,
    )


def _committed_paused_worktree(repo: Path) -> Path:
    """Make the incident through public CLI calls, never by patching queue records."""
    _init_repo(repo)
    assert run_cli(repo, "phase", "add", "P1", "--title", "one")[0] == 0
    assert (
        run_cli(
            repo, "task", "add", "PAUSED", "--title", "paused", "--phase", "P1", "--globs", "a.py"
        )[0]
        == 0
    )
    code, out, err = run_cli(repo, "--json", "claim", "PAUSED", agent="lane-a")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("checkpoint = True\n")
    subprocess.run(["git", "-C", str(tree), "add", "a.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tree),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.com",
            "commit",
            "-qm",
            "checkpoint",
        ],
        check=True,
    )
    code, out, err = run_cli(repo, "pause", "PAUSED", "--note", "next: gates", agent="lane-a")
    assert code == 0, out + err
    assert (
        subprocess.run(
            ["git", "-C", str(tree), "status", "--porcelain"], capture_output=True, text=True
        ).stdout
        == ""
    )
    return tree


def _unclean_paused_worktree(repo: Path) -> Path:
    """Pause through the public CLI with a real pre-commit refusal preserving dirty work."""
    _init_repo(repo)
    assert run_cli(repo, "task", "add", "PAUSED", "--title", "paused", "--globs", "a.py")[0] == 0
    code, out, err = run_cli(repo, "--json", "claim", "PAUSED", agent="lane-a")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("unsaved = True\n")
    hooks = repo / "refusing-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    subprocess.run(["git", "-C", str(tree), "config", "core.hooksPath", str(hooks)], check=True)
    code, out, err = run_cli(repo, "pause", "PAUSED", "--note", "repair the commit", agent="lane-a")
    assert code == 0, out + err
    assert (tree / "a.py").is_file()
    return tree


def test_b92_dispatch_turns_real_clean_pause_into_executable_resume(repo):
    """B92d56a6af6: dispatch@1 must expose the monitor's resume route to the local agent."""
    _committed_paused_worktree(repo)

    out = dispatch(repo, agent="controller", briefs=False)

    assert out.exit == 0, out.reason
    assert out.data["starts"] == []  # no launch template: the old route silently offered nothing
    rows = out.data.get("actions", [])
    assert [(r.get("verb"), r.get("item")) for r in rows] == [("resume", "PAUSED")]
    row = rows[0]
    assert row["id"] == "resume:PAUSED" and row["kind"] == "continuation"
    assert row["state"] == "actionable" and row["blocker"]["kind"] == "clean_pause"
    assert row["owner"] == "controller"
    assert row["deadline_at"] > 0 and row["attempt_budget"] > 0
    assert row["agent_action"]["call"] == {
        "tool": "ddflow_claim",
        "arguments": {"id": "PAUSED", "as_agent": "controller"},
    }
    assert row["agent_action"]["prompt"] == {"name": "implement", "arguments": {"scope": "PAUSED"}}


def test_b92_dispatch_phase_does_not_leak_unrelated_monitor_actions(repo):
    """The new monitor rows must honour dispatch's pre-existing phase scope."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "phase", "add", "P2", "--title", "two")[0] == 0
    assert run_cli(repo, "task", "add", "OTHER", "--title", "other", "--phase", "P2")[0] == 0

    out = dispatch(repo, agent="controller", phase="P1", briefs=False)

    rows = out.data.get("actions", [])
    assert [(r.get("verb"), r.get("item")) for r in rows] == [("resume", "PAUSED")]


def test_b92_dispatch_item_scope_is_derived_before_the_bounded_action_cap(repo):
    """RD#5: an item-scoped implement run must not let another item consume its action cap."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "higher", "--priority", "1")[0] == 0

    out = dispatch(repo, agent="controller", item="PAUSED", briefs=False)

    rows = out.data.get("actions", [])
    assert [(r.get("verb"), r.get("item")) for r in rows] == [("resume", "PAUSED")]
    phase_out = dispatch(repo, agent="controller", item="P1", briefs=False)
    assert [(r["verb"], r["item"]) for r in phase_out.data["actions"]] == [("resume", "PAUSED")]


def test_b92_all_pending_approvals_on_one_item_are_surfaced(repo):
    """Roborev 5390: independently answerable approvals cannot hide behind the oldest."""
    _committed_paused_worktree(repo)
    _request_paused_approval(repo, target="critic")
    _request_paused_approval(repo, target="standards")

    questions = [
        row
        for row in dispatch(repo, agent="controller", briefs=False).data["actions"]
        if row["verb"] == "question"
    ]

    assert len(questions) == 2
    assert all(row["approval"]["id"] and row["approval"]["digest"] for row in questions)
    assert len({row["approval"]["id"] for row in questions}) == 2
    assert {row["item"] for row in questions} == {"PAUSED"}
    assert all(row["state"] == "waiting_operator" for row in questions)


def test_b92_item_scope_is_ready_before_the_global_cap_cut(repo):
    """Standards#2: the scoped item must not lose its only slot to an out-of-scope item."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "higher", "--priority", "1")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == 0
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")[0] == 0

    out = dispatch(repo, agent="controller", item="PAUSED", briefs=False)

    assert [(r["verb"], r["item"]) for r in out.data["actions"]] == [("resume", "PAUSED")]


def test_b92_resume_budget_decrements_from_real_pause_resume_attempts(repo):
    """Standards#4: attempts come from the event ledger, not a fresh allowance each poll."""
    _committed_paused_worktree(repo)
    for expected in (2, 1):
        row = dispatch(repo, agent="controller", item="PAUSED", briefs=False).data["actions"][0]
        assert row["attempt_budget"] == expected and row["state"] == "actionable"
        code, out, err = run_cli(repo, "claim", "PAUSED", agent="worker-one")
        assert code == 0, out + err
        code, out, err = run_cli(
            repo, "pause", "PAUSED", "--note", "next attempt", agent="worker-one"
        )
        assert code == 0, out + err

    row = dispatch(repo, agent="controller", item="PAUSED", briefs=False).data["actions"][0]
    assert row["attempt_budget"] == 0 and row["state"] == "operator_unavailable"
    assert "ddflow claim PAUSED" in row["question"]
    assert "agent_action" not in row


def test_b92_unclean_pause_reclaims_consume_the_same_durable_budget(repo):
    """Roborev 5340: an unclean checkpoint is recovery, never an unlimited generic fill."""
    _unclean_paused_worktree(repo)
    cap = Config.load(repo).dispatch.resume_per_lane_h
    for expected in range(cap, 0, -1):
        row = dispatch(repo, agent="controller", item="PAUSED", briefs=False).data["actions"][0]
        assert row["verb"] == "recover"
        assert row["attempt_budget"] == expected and row["state"] == "actionable"
        agent = f"worker-{expected}"
        code, out, err = run_cli(repo, "claim", "PAUSED", agent=agent)
        assert code == 0, out + err
        code, out, err = run_cli(repo, "pause", "PAUSED", "--note", "still refused", agent=agent)
        assert code == 0, out + err

    row = dispatch(repo, agent="controller", item="PAUSED", briefs=False).data["actions"][0]
    assert row["verb"] == "recover"
    assert row["attempt_budget"] == 0 and row["state"] == "operator_unavailable"
    assert "agent_action" not in row and "ddflow claim PAUSED" in row["question"]


def _request_paused_approval(repo: Path, item: str = "PAUSED", target: str = "critic") -> None:
    code, out, err = run_cli(
        repo,
        "approvals",
        "request",
        "gate.skip.failed_review",
        "--item",
        item,
        "--target",
        target,
        "--reason",
        "current paused state",
        agent="controller",
    )
    assert code == 0, out + err


def test_b92_zero_action_budget_keeps_question_and_named_unavailable(repo):
    """Standards#1: questions do not consume the autonomous-action budget."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "higher", "--priority", "1")[0] == 0
    _request_paused_approval(repo)
    error, _ = append_config(repo, "\n[dispatch]\nactions_max=0\n")
    assert not error

    out = dispatch(repo, agent="controller", briefs=False)

    assert any(r["verb"] == "question" and r["item"] == "PAUSED" for r in out.data["actions"])
    assert any(
        r["state"] == "operator_unavailable" and r["item"] == "OTHER" for r in out.data["actions"]
    )
    assert run_cli(repo, "task", "add", "SECOND", "--title", "more")[0] == 0
    _request_paused_approval(repo, "SECOND")
    for cap in (0, 1):
        assert run_cli(repo, "config", "--set", "dispatch.actions_max", str(cap))[0] == 0
        rows = dispatch(repo, agent="controller", briefs=False).data["actions"]
        assert {r["item"] for r in rows if r["verb"] == "question"} == {"PAUSED", "SECOND"}


def test_b92_zero_global_budget_withholds_start_even_when_its_fill_row_is_omitted(
    repo, monkeypatch
):
    """Roborev 5350: unavailable work is decided before the single manual row is capped."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "independent")[0] == 0
    assert run_cli(repo, "config", "--set", "dispatch.resume_per_lane_h", "0")[0] == 0
    assert run_cli(repo, "config", "--set", "dispatch.actions_max", "0")[0] == 0
    real_fill = launch_fill

    def legacy_start(*args, **kwargs):
        starts, world = real_fill(*args, **kwargs)
        return [*list(starts), LaunchStart("OTHER", "controller")], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", legacy_start)

    out = dispatch(repo, agent="controller", briefs=False)

    assert out.data["actions"][0]["item"] == "PAUSED"
    assert out.data["actions"][0]["state"] == "operator_unavailable"
    assert all(row["item"] != "OTHER" for row in out.data["actions"])
    assert out.data["starts"] == []


def test_b92_task_scope_includes_ready_children(repo):
    """Roborev 5380: task and phase scopes both cover descendants, not only literal ids."""
    _init_repo(repo)
    assert run_cli(repo, "task", "add", "UMB", "--title", "umbrella")[0] == 0
    assert run_cli(repo, "task", "add", "CHILD", "--parent", "UMB", "--title", "ready")[0] == 0

    out = dispatch(repo, agent="controller", item="UMB", briefs=False)

    row = out.data["actions"][0]
    assert row["verb"] == "fill" and row["item"] == "CHILD"
    assert row["state"] == "actionable"


def test_b92_recovery_waits_instead_of_exceeding_an_occupied_slot(repo):
    """Roborev 5362: a recovery claim needs the same free-slot admission as other work."""
    _init_repo(repo)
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
    assert (
        run_cli(repo, "task", "add", "W", "--title", "interrupted", "--globs", "paths/w.py")[0] == 0
    )
    code, out, err = run_cli(repo, "claim", "W", agent="foreign-lane")
    assert code == 0, out + err
    LEASES.expire(EventLog(repo, "tester"), "W", reason="fixture crash")
    real_plan = monitor.__globals__["plan"]

    def revisiting_plan(state, *args, **kwargs):
        result = real_plan(state, *args, **kwargs)
        return SimpleNamespace(ready=(state.items["W"],), bugs=())

    monkeypatch.setattr("ddflow.services.orchestrator.plan", revisiting_plan)

    actions = dispatch(repo, agent="controller", briefs=False).data["actions"]

    assert [row["verb"] for row in actions if row["item"] == "W"] == ["recover"]


def test_b92_overlapping_recovery_globs_are_serialized(repo):
    """Roborev 5385: recovery shares the claim/plan glob-admission predicate."""
    _init_repo(repo)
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


def test_b92_recovery_respects_ordinary_vs_reserved_slots(repo):
    """Roborev 5385: only reserved-eligible work may take the remaining reserved share."""
    _init_repo(repo)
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


def test_b92_live_resource_shortfall_blocks_recovery_under_both_policies(repo):
    """Roborev 5386: physical resources are admission, regardless of readiness display policy."""
    _init_repo(repo)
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


def test_b92_reserved_claims_clamp_ordinary_share(repo):
    """Roborev 5388: two reserved recoveries cannot leave ordinary work a third slot."""
    _init_repo(repo)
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


def test_b92_same_pass_recovery_resources_are_allocated(repo):
    """Roborev 5386: earlier admitted resource claims spend the same-pass capacity."""
    _init_repo(repo)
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


def test_b92_no_worktree_recovery_uses_a_free_flight_slot(repo):
    """Roborev 5363: tree exhaustion does not block an item that takes no worktree."""
    _init_repo(repo)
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
    assert row["verb"] == "question" and row["state"] == "waiting_operator"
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
    assert row["verb"] == "fill" and row["item"] == "LOW"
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
    assert by_item["Z"]["verb"] == "fill" and by_item["Z"]["state"] == "actionable"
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

    assert by_item["OTHER"]["verb"] == "fill"
    assert by_item["OTHER"]["state"] == "actionable"
    assert by_item["PAUSED"]["verb"] == "question"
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
    assert any(r["verb"] == "question" and r["item"] == "PAUSED" for r in out.data["actions"])


def _paused_with_approval(log, cfg, *, ttl_s: float) -> None:
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "PAUSED", parent="P1", priority=1)
    _task(log, "INDEPENDENT", parent="P1", priority=2)
    log.append(
        "item.paused",
        "PAUSED",
        {"note": "next: review", "sha": "abc123", "branch": "ddflow/PAUSED", "uncommitted": 0},
    )
    ASK.request(
        log,
        cfg,
        ask_id="Qpaused",
        subject="PAUSED",
        text="Approve exactly this paused-item review?",
        digest="abc123digest",
        command=ASK.Command(
            verb="review.force",
            tier="T2",
            min_level=1,
            canon=json.dumps({"item": "PAUSED", "target": "critic"}),
        ),
        ttl_s=ttl_s,
        now=100.0,
    )


def test_b92_pending_approval_is_an_exact_question_not_a_claim(log, cfg):
    """B92d56a6af6: an existing person decision must carry its own id/digest/expiry."""
    _paused_with_approval(log, cfg, ttl_s=60.0)
    st = fold(log.read_all())

    acts = monitor(cfg, st, agent="controller", now=100.0)

    by_item = {a.item: a for a in acts}
    assert by_item["PAUSED"].verb == "question"
    assert by_item["INDEPENDENT"].verb == "fill"  # unrelated work does not park globally
    row = action_row(cfg, by_item["PAUSED"], owner="controller", now=100.0)
    assert row["state"] == "waiting_operator" and row["owner"] == "operator"
    assert row["approval"] == {
        "id": "Qpaused",
        "digest": "abc123digest",
        "expires_at": st.asks["Qpaused"]["expires_at"],
    }
    assert row["agent_action"]["question"] == "Approve exactly this paused-item review?"
    assert "Approve exactly this paused-item review?" in row["question"]
    # Embedded cross-agent route: the controller differs from the requesting lane.
    assert "mcp" not in row["next_call"]
    assert row["agent_action"]["approval"]["id"] == "Qpaused"
    targeted = action_row(
        cfg, by_item["PAUSED"], owner="controller", now=100.0, repo="/tmp/target with space"
    )
    assert targeted["next_call"]["cli"].endswith(" --repo '/tmp/target with space'")


def test_b92_scoped_monitor_does_not_leak_pending_decisions(log, cfg):
    """Delta-RD#10 falsifier: the final scope filter applies to synthesized questions too."""
    _paused_with_approval(log, cfg, ttl_s=60.0)
    st = fold(log.read_all())

    acts = monitor(cfg, st, agent="controller", now=100.0, scope={"INDEPENDENT"})

    assert [(a.verb, a.item) for a in acts] == [("fill", "INDEPENDENT")]


def test_b92_merged_item_completes_despite_a_stale_pending_approval(log, cfg):
    """RD#4: landed work must not park behind an approval that no longer gates it."""
    _paused_with_approval(log, cfg, ttl_s=60.0)
    log.append("worktree.merged", "PAUSED", {"sha": "abc123", "branch": "ddflow/PAUSED"})
    st = fold(log.read_all())

    (action,) = [a for a in monitor(cfg, st, now=100.0) if a.item == "PAUSED"]

    assert action.verb == "complete"
    assert action_row(cfg, action, owner="controller", now=100.0)["next_call"]["cli"].endswith(
        "complete PAUSED --agent controller"
    )
    handoff = continuation_row(
        cfg, st, st.items["PAUSED"], note="stop", owner="controller", now=100.0
    )
    assert handoff["verb"] == "complete"


def test_b92_expired_approval_does_not_create_an_endless_wait(log, cfg):
    """B92d56a6af6: expiry returns to resume; the ordinary refusal route makes any new ask."""
    _paused_with_approval(log, cfg, ttl_s=1.0)
    st = fold(log.read_all())

    (action,) = [a for a in monitor(cfg, st, agent="controller", now=200.0) if a.item == "PAUSED"]

    assert action.verb == "resume"


def test_b92_zero_resume_budget_is_an_explicit_operator_unavailable_question(cfg):
    """B92d56a6af6: an offline/noninteractive policy must never look like a silent retry."""
    cfg.dispatch.resume_per_lane_h = 0
    row = action_row(cfg, Act("resume", "PAUSED"), owner="controller", now=100.0)

    assert row["item"] == "PAUSED" and row["state"] == "operator_unavailable"
    assert row["owner"] == "operator" and row["attempt_budget"] == 0
    assert row["deadline_at"] == 100 + cfg.lease.ttl_s
    assert "Resume PAUSED manually" in row["question"]
    assert "agent_action" not in row


def test_b92_zero_budget_question_names_each_exact_operation(cfg):
    """Critic-followup: complete/fill/recover must not be told to resume a checkpoint."""
    cfg.dispatch.actions_max = 0
    for verb in ("complete", "fill", "recover", "resume"):
        row = action_row(cfg, Act(verb, "PAUSED"), owner="controller", now=100.0)
        assert row["question"].startswith(f"{verb.capitalize()} PAUSED manually")
        assert row["next_call"]["cli"] in row["question"]


def test_b92_unavailable_recovery_does_not_spend_an_independent_action_slot(cfg):
    """Roborev#1: autonomous slots count available work, not informational manual repairs."""
    cfg.dispatch.actions_max = 1
    cfg.dispatch.resume_per_lane_h = 0

    rows = _bounded_action_rows(
        cfg, [Act("recover", "STALL"), Act("fill", "OTHER")], owner="controller", now=100.0
    )

    assert rows[0]["verb"] == "recover" and rows[0]["state"] == "operator_unavailable"
    assert rows[1]["verb"] == "fill" and rows[1]["state"] == "actionable"


def test_b92_live_peer_pause_is_never_reclaimed(log, cfg):
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "PAUSED", parent="P1", priority=1)
    log.append("item.paused", "PAUSED", {"uncommitted": 0, "sha": "abc123"})
    log.append("lease.acquired", "PAUSED", {"holder": "peer", "at": 100.0, "ttl_s": 1800})
    st = fold(log.read_all())

    assert [a for a in monitor(cfg, st, agent="controller", now=100.0) if a.item == "PAUSED"] == []


def test_b92_stale_pause_keeps_a_bounded_claim_revalidation(log, cfg):
    """Stale branches revalidate through an executable claim, never a dry-run recovery loop."""
    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "PAUSED", parent="P1", priority=1)
    log.append(
        "item.paused",
        "PAUSED",
        {"uncommitted": 0, "sha": "abc123", "branch": "ddflow/PAUSED"},
    )
    st = fold(log.read_all())
    deadline = epoch(st.items["PAUSED"].paused["at"]) + cfg.lease.ttl_s

    (action,) = [a for a in monitor(cfg, st, now=deadline + 1) if a.item == "PAUSED"]

    assert action.verb == "resume"
    assert "reverify" in action.why
    row = action_row(cfg, action, owner="controller", now=deadline + 1)
    assert row["attempt_budget"] == cfg.dispatch.resume_per_lane_h
    assert row["next_call"]["cli"] == "ddflow claim PAUSED --agent controller"


def test_b92_stale_no_worktree_pause_keeps_an_executable_claim(repo):
    """Roborev: no recovery artifact means claim, never a recover exit-2 loop."""
    _init_repo(repo)
    assert (
        run_cli(repo, "task", "add", "NOSTALE", "--title", "no tree", "--tag", "no-worktree")[0]
        == 0
    )
    code, out, err = run_cli(repo, "--json", "claim", "NOSTALE", agent="lane-no-tree")
    assert code == 0, out + err
    assert not json.loads(out).get("worktree")
    code, out, err = run_cli(repo, "pause", "NOSTALE", "--note", "continue", agent="lane-no-tree")
    assert code == 0, out + err
    future = CLOCK.wall() + Config.load(repo).lease.ttl_s + 1

    row = dispatch(repo, agent="controller", item="NOSTALE", now=future, briefs=False).data[
        "actions"
    ][0]
    assert row["verb"] == "resume"
    assert row["next_call"]["cli"] == f"ddflow claim NOSTALE --agent controller --repo {repo}"
    code, out, err = run_cli(repo, "claim", "NOSTALE", agent="next-lane")
    assert code == 0, out + err


def test_b92_stale_worktree_pause_executes_its_claim_and_spends_budget(repo):
    """The advertised action must advance to a real acquire, not repeat a dry-run plan."""
    _committed_paused_worktree(repo)
    future = CLOCK.wall() + Config.load(repo).lease.ttl_s + 1

    row = dispatch(repo, agent="controller", item="PAUSED", now=future, briefs=False).data[
        "actions"
    ][0]
    assert row["verb"] == "resume"
    assert row["next_call"]["cli"] == f"ddflow claim PAUSED --agent controller --repo {repo}"
    code, out, err = run_cli(repo, "claim", "PAUSED", agent="next-lane")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "pause", "PAUSED", "--note", "revalidated", agent="next-lane")
    assert code == 0, out + err

    following = dispatch(repo, agent="controller", item="PAUSED", briefs=False).data["actions"][0]
    assert following["verb"] == "resume" and following["attempt_budget"] == 1


def test_b92_stop_handoff_does_not_resume_an_unclean_checkpoint(log, cfg):
    """RD#3: an unclean pause is budgeted recovery, never a clean resume or raw fill."""
    log.append("task.added", "PAUSED", {"title": "paused"})
    log.append("item.paused", "PAUSED", {"uncommitted": 1, "not_committed": "git refused"})
    st = fold(log.read_all())
    item = st.items["PAUSED"]

    assert (
        continuation_row(cfg, st, item, note="stop", owner="controller", now=100.0)["verb"]
        == "recover"
    )


def test_b92_stop_handoff_claims_a_stale_checkpoint_for_revalidation(log, cfg):
    log.append("task.added", "PAUSED", {"title": "paused"})
    log.append(
        "item.paused",
        "PAUSED",
        {"uncommitted": 0, "sha": "abc123", "branch": "ddflow/PAUSED"},
    )
    st = fold(log.read_all())
    item = st.items["PAUSED"]
    now = epoch(item.paused["at"]) + cfg.lease.ttl_s + 1

    row = continuation_row(cfg, st, item, note="stop", owner="controller", now=now)

    assert row["verb"] == "resume" and "reverify" in row["blocker"]["detail"]


def test_b92_missing_cleanliness_keys_do_not_hide_a_nonzero_unclean_count(log, cfg):
    """Critic#1 falsifier: missing keys mean no dirty files; a nonzero count still blocks resume."""
    log.append("task.added", "PAUSED", {"title": "paused"})
    log.append("item.paused", "PAUSED", {})
    missing = fold(log.read_all())
    log.append("item.paused", "PAUSED", {"uncommitted": 2, "not_committed": "dirty"})
    dirty = fold(log.read_all())

    assert monitor(cfg, missing)[0].verb == "resume"
    assert monitor(cfg, dirty)[0].verb == "recover"


def test_b92_bare_release_preserves_ttl_evidence_for_the_next_acquisition(log, cfg):
    """Critic#7: release is not an attempt, but it must not erase measured lapse evidence."""
    now = CLOCK.wall()
    log.append("task.added", "PAUSED", {"title": "paused"})
    log.append("item.started", "PAUSED", {})
    lapsed_ago = now - (10 + cfg.lease.grace_s + 100)
    log.append(
        "lease.acquired",
        "PAUSED",
        {"holder": "peer", "event": "old", "at": lapsed_ago, "ttl_s": 10},
    )
    log.append("lease.released", "PAUSED", {"holder": "peer", "event": "old"})
    log.append(
        "lease.acquired",
        "PAUSED",
        {"holder": "controller", "event": "new", "at": now, "ttl_s": 1800},
    )

    events = log.read_all()
    check_at = CLOCK.wall()
    acquisitions = [e for e in events if e.kind == "lease.acquired"]
    assert len(acquisitions) == 2
    assert acquisitions[1].data["at"] - acquisitions[0].data["at"] > 10 + cfg.lease.grace_s
    assert check_at - cfg.recovery.window_s <= epoch(acquisitions[1].ts) <= check_at
    assert remaining_resume_attempts(events, cfg, check_at).get("PAUSED") == 1

    log.append("lease.released", "PAUSED", {"holder": "controller", "event": "new"})
    immediate_at = CLOCK.wall()
    log.append(
        "lease.acquired",
        "PAUSED",
        {"holder": "controller", "event": "immediate", "at": immediate_at, "ttl_s": 1800},
    )
    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())["PAUSED"] == 0


def test_b92_metadata_only_retarget_does_not_hide_a_ttl_lapsed_attempt(log, cfg):
    """Roborev 5370: only a genuine heartbeat at= timestamp renews lapse evidence."""
    now = CLOCK.wall()
    log.append("task.added", "STALL", {"title": "stalled"})
    log.append("item.started", "STALL", {})
    log.append(
        "lease.acquired",
        "STALL",
        {"holder": "peer", "event": "old", "at": now - 10000, "ttl_s": 10},
    )
    log.append("lease.renewed", "STALL", {"holder": "peer", "event": "old", "globs": ["new/**"]})
    log.append(
        "lease.acquired",
        "STALL",
        {"holder": "controller", "event": "new", "at": now, "ttl_s": 1800},
    )

    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())["STALL"] == 1


def test_b92_late_foreign_renewal_cannot_hide_next_lapsed_acquisition(log, cfg):
    """Roborev 5374: replay each lease generation's holder and monotonic activity."""
    cfg.lease.grace_s = 0
    now = CLOCK.wall()
    log.append("task.added", "STALL", {"title": "stalled"})
    log.append("item.started", "STALL", {})
    for holder, offset, event in (("A", 100, "a"), ("B", 80, "b")):
        log.append(
            "lease.acquired",
            "STALL",
            {"holder": holder, "event": event, "at": now - offset, "ttl_s": 10},
        )
    log.append("lease.renewed", "STALL", {"holder": "A", "event": "a", "at": now - 50})
    log.append(
        "lease.acquired",
        "STALL",
        {"holder": "C", "event": "c", "at": now - 40, "ttl_s": 1800},
    )

    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())["STALL"] == 0


def test_b92_renewals_normalize_legacy_holder_identity(log, cfg):
    """Duck#13: missing and numeric holders still renew their own consistent generation."""
    cfg.lease.grace_s = 0
    now = CLOCK.wall()
    for item, holder in (("MISSING", None), ("NUMERIC", 7)):
        log.append("task.added", item, {"title": item})
        log.append("item.started", item, {})
        log.append("lease.acquired", item, {"holder": holder, "at": now - 100, "ttl_s": 10})
        renewal = {"at": now - 90}
        if holder is not None:
            renewal["holder"] = holder
        log.append("lease.renewed", item, renewal)
        log.append("lease.acquired", item, {"holder": holder, "at": now - 80, "ttl_s": 20})

    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall()) == {}


def test_b92_running_release_reclaims_spend_the_resume_budget(log, cfg):
    """Roborev 5394: repeated release/reclaim of RUNNING work is recovery, not a first claim."""
    now = CLOCK.wall()
    log.append("task.added", "STALL", {"title": "stalled"})
    log.append("item.started", "STALL", {})
    for offset in (100, 50, 0):
        log.append(
            "lease.acquired",
            "STALL",
            {"holder": "controller", "at": now - offset, "ttl_s": 1800},
        )
        if offset:
            log.append("lease.released", "STALL", {"holder": "controller"})

    remaining = remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())
    assert remaining["STALL"] == 0
    row = action_row(
        cfg,
        Act("recover", "STALL", holder="controller"),
        owner="controller",
        now=now,
        remaining=remaining["STALL"],
    )
    assert row["state"] == "operator_unavailable"


def test_b92_adopted_harness_worktree_requires_a_person_decision(cfg, monkeypatch):
    """Roborev 5394: adopted=True is harness ownership, never autonomous re-leasing."""
    foreign = Act("recover", "ONGOING", holder="other-lane")
    independent = Act("fill", "INDEPENDENT")
    adopted = SimpleNamespace(
        item="ONGOING",
        kind="expired_lease",
        holder="other-lane",
        salvageable=None,
        dirty_files=0,
        adopted=True,
    )
    monkeypatch.setattr(LEASES, "scan", lambda *_args, **_kwargs: [adopted])
    blocks = _foreign_recovery_blocks(
        object(), cfg, Path("unused"), object(), [foreign, independent], "controller", 100.0
    )
    assert "harness-owned" in blocks["ONGOING"]
    assert "INDEPENDENT" not in blocks
    rows = _bounded_action_rows(
        cfg, [foreign, independent], "controller", 100.0, recovery_blocks=blocks
    )
    assert rows[0]["state"] == "operator_unavailable"
    assert rows[0]["next_call"]["mcp"]["tool"] == "ddflow_claim"
    assert rows[1]["state"] == "actionable"


def test_b92_zero_action_budget_preserves_a_live_exact_question(cfg):
    """Critic-delta falsifier: question returns before any CLI-dependent budget text."""
    cfg.dispatch.actions_max = 0
    act = Act(
        "question",
        "PAUSED",
        "operator decision pending",
        {
            "id": "Qexact",
            "text": "Approve exactly this state?",
            "digest": "abc123",
            "expires_at": "2026-11-26T18:00:00Z",
        },
    )

    row = action_row(cfg, act, owner="controller", now=100.0)

    assert row["state"] == "waiting_operator" and row["approval"]["id"] == "Qexact"
    assert row["question"].startswith("Approve exactly this state?")
