"""The orchestrator monitor on pending approvals, pauses and lease evidence (Bd43790a326)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli
from test_orchestrator_monitor import (
    _committed_paused_worktree,
    _init_repo,
    _task,
)

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.api.dispatch import _admit_rows, _foreign_recovery_blocks, dispatch
from ddflow.config import Config
from ddflow.core.clock import epoch
from ddflow.core.model import fold
from ddflow.services import leases as LEASES
from ddflow.services.ask import engine as ASK
from ddflow.services.dispatch.actions import contract
from ddflow.services.orchestrator import (
    Act,
    action_row,
    continuation_row,
    monitor,
    remaining_resume_attempts,
)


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

    rows = contract(
        cfg,
        _admit_rows(
            cfg, [Act("recover", "STALL"), Act("fill", "OTHER")], owner="controller", now=100.0
        ),
        controller="controller",
    )["actions"]
    by_verb = {row["verb"]: row for row in rows}

    assert by_verb["recover"]["state"] == "operator_unavailable"
    assert by_verb["refill"]["state"] == "actionable"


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
    rows = contract(
        cfg,
        _admit_rows(cfg, [foreign, independent], "controller", 100.0, recovery_blocks=blocks),
        controller="controller",
    )["actions"]
    by_verb = {row["verb"]: row for row in rows}
    assert by_verb["recover"]["state"] == "operator_unavailable"
    assert by_verb["recover"]["next_call"]["mcp"]["tool"] == "ddflow_claim"
    assert by_verb["refill"]["state"] == "actionable"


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


def test_lane_resume_consumes_then_exhausts_the_advisor_resume_budget(log, cfg, repo, monkeypatch):
    from test_dispatch_lifecycle import _steering_fixture

    from ddflow.services import parking

    _steering_fixture(repo, monkeypatch, "mine", "auto")
    cfg.dispatch.resume_per_lane_h = 2
    st = SimpleNamespace(parked={"PAUSED": {"state": "parked"}})
    log.append("lane.parked", "PAUSED", {"holder": "controller"})

    parking.resume(log, st, "PAUSED", by="controller")
    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())["PAUSED"] == 1

    cfg.dispatch.resume_per_lane_h = 1
    log.append("lane.parked", "PAUSED", {"holder": "controller"})
    parking.resume(log, st, "PAUSED", by="controller")
    assert remaining_resume_attempts(log.read_all(), cfg, CLOCK.wall())["PAUSED"] == 0

    result = dispatch(repo, agent="controller", briefs=False)
    action = next(a for a in result.data["actions"] if a["verb"] == "resume")
    assert action["mode"] == "ask"
    assert action["state"] == "waiting_operator"
    assert action["attempt_budget"] == 0
    assert action["blocker"]["kind"] == "resume_budget"
    assert "ddflow lanes resume own-lane" in action["next_call"]["cli"]
    assert result.data["moves"] == []
