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

from conftest import run_cli

from ddflow.adapters import proc as PROC
from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api.dispatch import _foreign_recovery_blocks, dispatch
from ddflow.config import Config
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.core.schedule import plan
from ddflow.infra.log import EventLog
from ddflow.services import leases as LEASES
from ddflow.services.lanes import owner_scope as OS
from ddflow.services.orchestrator import (
    Act,
    action_row,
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


def test_b92_foreign_expired_lease_uses_its_executable_measured_adoption(repo, monkeypatch):
    """The emitted CLI adopts the clean foreign lease under the advertised controller."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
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


def test_b92_foreign_expired_lease_adopts_via_the_exact_mcp_payload(repo, monkeypatch):
    """Critic#6 refutation: adopt is a declared boolean and the real MCP route executes it."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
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


def test_b92_unmarked_ttl_lapsed_adoption_spends_resume_budget(repo, monkeypatch):
    """Roborev 5314: wall-clock expiry needs no marker to bind the next recovery attempt."""
    _init_repo(repo)
    _own_recovery_lanes(repo, monkeypatch)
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
    _own_recovery_lanes(repo, monkeypatch)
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
    assert by_item["OTHER"]["verb"] == "refill"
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


def _own_recovery_lanes(repo: Path, monkeypatch) -> None:
    """Make claims in this test belong to the control session that runs the tick."""
    from test_lane_owner_epoch import _controller

    _controller(monkeypatch, repo.parent, "s-recovery-controller", PROC.current_pid())
    # These tests are about admission; which owner counts as dead is judged, against the
    # recovery pass, in tests/test_dispatch_owner_alive.py.
    monkeypatch.setattr(OS, "refusal", lambda *_args: "")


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


def _request_paused_approval(repo: Path, item: str = "PAUSED", target: str = "critic") -> None:
    failed = ("--outcome", "failed", "--reason", "a finding")  # only that can be set aside
    code, out, err = run_cli(repo, "gate", "record", item, target, *failed)
    assert code == 0, out + err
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


def test_explicit_resume_and_its_claim_spend_one_attempt():
    """Roborev 7715: acquire, park, explicit resume, then the claim is one attempt."""
    from datetime import UTC, datetime

    from ddflow.config import Config
    from ddflow.services.orchestrator import remaining_resume_attempts

    cfg = Config()
    cfg.dispatch.resume_per_lane_h = 2
    now = 10_000.0

    def event(kind, at, **data):
        return Event(
            kind=kind,
            subject="X",
            data={"at": at, "ttl_s": 10, **data},
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
        )

    events = [
        event("lease.acquired", now - 3000, holder="a"),
        event("lane.parked", now - 2000),
        event("lane.resumed", now - 1000),
        event("lease.acquired", now - 900, holder="b"),
    ]
    assert remaining_resume_attempts(events, cfg, now) == {"X": 1}


def test_old_and_recent_duplicate_acquisitions_spend_one_launch():
    """Roborev 7725: only a generation's first claim is a launch, whatever its age."""
    from datetime import UTC, datetime

    from ddflow.services.orchestrator import remaining_launches

    cfg = Config()
    cfg.dispatch.launches_per_h = 3
    now = 100_000.0

    def acquired(item, at):
        return Event(
            kind="lease.acquired",
            subject=item,
            data={"at": at, "holder": "a"},
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
        )

    events = [acquired("X", now - 7200), acquired("X", now - 60), acquired("Y", now - 30)]
    assert remaining_launches(events, cfg, now) == 2
