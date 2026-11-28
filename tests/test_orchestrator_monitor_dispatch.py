"""The orchestrator monitor through dispatch on a real repository: paused work, budgets and scope (Bd43790a326)."""

from __future__ import annotations

from conftest import append_config, run_cli
from test_orchestrator_monitor import (
    _committed_paused_worktree,
    _init_repo,
    _request_paused_approval,
    _unclean_paused_worktree,
)

from ddflow.api.dispatch import dispatch
from ddflow.config import Config
from ddflow.services.dispatch.plan import Start as LaunchStart
from ddflow.services.dispatch.plan import fill as launch_fill


def test_b92_dispatch_turns_real_clean_pause_into_executable_resume(repo):
    """B92d56a6af6: dispatch@2 must expose the monitor's resume route to the local agent."""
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
        if row["verb"] == "approve-relay"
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


def test_b92_zero_action_budget_keeps_question_and_named_unavailable(repo):
    """Standards#1: questions do not consume the autonomous-action budget."""
    _committed_paused_worktree(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "higher", "--priority", "1")[0] == 0
    _request_paused_approval(repo)
    error, _ = append_config(repo, "\n[dispatch]\nactions_max=0\n")
    assert not error

    out = dispatch(repo, agent="controller", briefs=False)

    assert any(r["verb"] == "approve-relay" and r["item"] == "PAUSED" for r in out.data["actions"])
    assert any(
        r["state"] == "operator_unavailable" and r["item"] == "OTHER" for r in out.data["actions"]
    )
    assert run_cli(repo, "task", "add", "SECOND", "--title", "more")[0] == 0
    _request_paused_approval(repo, "SECOND")
    for cap in (0, 1):
        assert run_cli(repo, "config", "--set", "dispatch.actions_max", str(cap))[0] == 0
        rows = dispatch(repo, agent="controller", briefs=False).data["actions"]
        assert {r["item"] for r in rows if r["verb"] == "approve-relay"} == {"PAUSED", "SECOND"}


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
    assert row["verb"] == "refill" and row["item"] == "CHILD"
    assert row["state"] == "actionable"
