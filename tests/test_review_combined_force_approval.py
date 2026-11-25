"""Regression tests for bug Bea2c015b5e."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

GATES = "rubber_duck,critic"


def _setup(repo: Path, tmp_path: Path, under: int = 1) -> Path:
    seen = tmp_path / "reviewer-calls"
    reviewer = tmp_path / "fake-reviewer"
    reviewer.write_text(
        f"#!/bin/sh\ncat >/dev/null\nprintf 'call\\n' >> '{seen}'\necho 'STATUS: NO FINDINGS'\n"
    )
    reviewer.chmod(reviewer.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        f"[review]\nmax_rounds = 1\ncombined_under_lines = {under}\n"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{reviewer}"\n'
        'model = "gemini-2.5-pro"\nhedge = 1\ngates = ["critic", "rubber_duck"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\ny = 2\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "work")
    return seen


def _item(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False).items["T1"]


def _approval(repo: Path) -> str:
    out = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="combined re-review after main moved",
        approval="request",
        agent="bot",
    )
    assert out.exit == 3, out.reason
    code, pending, err = run_cli(repo, "--json", "approvals", "pending")
    assert code == 0, err
    rows = json.loads(pending)["approvals_pending"]
    assert len(rows) == 1, rows
    row = rows[0]
    code, _out, err = run_cli(
        repo, "approvals", "approve", row["id"], "--digest", row["digest"][:12]
    )
    assert code == 0, err
    return row["id"]


@pytest.mark.parametrize("under", [0, 1])
def test_combined_forced_round_spends_one_approval_for_all_gates(repo, tmp_path, under):
    """Bea2c015b5e: one forced combined round must not ask for a second approval."""
    seen = _setup(repo, tmp_path, under)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    for gate in GATES.split(","):
        assert _item(repo).gates[gate].evidence["excluded_paths"] == []
    (repo / "x.py").write_text("x = 1\ny = 3\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "new work")
    approval = _approval(repo)
    calls_before = seen.read_text().count("call")

    out = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="combined re-review after main moved",
        approval=approval,
        agent="bot",
    )

    assert out.exit == 0, out.reason
    assert seen.read_text().count("call") == calls_before + 1
    it = _item(repo)
    for gate in GATES.split(","):
        evidence = it.gates[gate].evidence
        assert evidence["rounds"] == 2
        assert set(evidence["combined_gates"]) == set(GATES.split(","))
        assert approval in evidence["budget_forced"]

    replay = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="an unapproved extra round",
        approval=approval,
        agent="bot",
    )
    assert replay.exit == 3
    assert "request a new approval" in replay.reason
    assert seen.read_text().count("call") == calls_before + 1


def test_mixed_round_counts_do_not_reuse_first_in_budget_gate(repo, tmp_path):
    """An in-budget first gate must not repeatedly authorize its capped sibling."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate="critic", item="T1", branch="feat")
    assert first.exit == 0, first.reason
    (repo / "x.py").write_text("x = 1\ny = 3\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "new work for mixed rounds")
    approval = _approval(repo)
    calls_before = seen.read_text().count("call")

    out = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="one capped gate, one in-budget gate",
        approval=approval,
        agent="bot",
    )

    assert out.exit == 0, out.reason
    assert seen.read_text().count("call") == calls_before + 1
    it = _item(repo)
    rubber = it.gates["rubber_duck"].evidence
    critic = it.gates["critic"].evidence
    assert set(rubber["combined_gates"]) == set(GATES.split(","))
    assert approval in rubber["budget_forced"]
    assert approval in critic["budget_forced"]

    replay = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="one capped gate, one in-budget gate",
        approval=approval,
        agent="bot",
    )
    assert replay.exit == 3
    assert seen.read_text().count("call") == calls_before + 1


def test_unapproved_agent_force_cannot_combine_past_cap(repo, tmp_path):
    """An in-budget first gate must never authorize its capped sibling without approval."""
    seen = _setup(repo, tmp_path, under=150)
    first = api.review(repo, gate="critic", item="T1", branch="feat")
    assert first.exit == 0, first.reason
    (repo / "x.py").write_text("x = 1\ny = 3\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "new work for the unapproved force")
    calls_before = seen.read_text().count("call")

    out = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        force=True,
        reason="agent has no operator approval",
        agent="bot",
    )

    assert out.exit == 3
    assert seen.read_text().count("call") == calls_before + 1
    assert _item(repo).gates["critic"].evidence["rounds"] == 1


def test_forced_delta_stays_gate_by_gate(repo, tmp_path):
    """Approval for a forced round never turns an explicit delta into a combined full round."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    (repo / "x.py").write_text("x = 1\ny = 3\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "new work for the delta")
    calls_before = seen.read_text().count("call")

    out = api.review(
        repo,
        gate=GATES,
        item="T1",
        branch="feat",
        delta=True,
        force=True,
        reason="explicit delta scope",
        approval="a-person-does-not-need-an-approval",
    )

    assert out.exit == 0, out.reason
    assert seen.read_text().count("call") == calls_before + 2
    it = _item(repo)
    for gate in GATES.split(","):
        evidence = it.gates[gate].evidence
        assert evidence["review_kind"] == "delta"
        assert "combined_gates" not in evidence


@pytest.mark.parametrize("exclusion", ["pin", "glob"])
def test_excluded_only_merge_keeps_review_fresh(repo, tmp_path, monkeypatch, exclusion):
    """Bea2c015b5e: excluded content was never review-covered; real source changes stale it."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # isolated fixture repo is safe
    from ddflow.api import lifecycle
    from ddflow.infra import worktree as worktrees

    reviewer = tmp_path / "fake-reviewer"
    reviewer.write_text("#!/bin/sh\ncat >/dev/null\necho 'STATUS: NO FINDINGS'\n")
    reviewer.chmod(reviewer.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    exclude_globs = 'exclude_globs = ["default.toml"]\n' if exclusion == "glob" else ""
    (repo / ".ddflow" / "config.toml").write_text(
        f"[worktree]\nenabled = true\n[review]\nmax_rounds = 1\n{exclude_globs}"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{reviewer}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic"]\n'
    )
    if exclusion == "pin":
        (repo / ".ddflow" / "pins.toml").write_text(
            '[[pin]]\nname = "default"\nfiles = ["default.toml"]\n'
            'check = ["sh", "-c", "grep -q \'^value = 1$\' default.toml"]\n'
            'regen = ["sh", "-c", "printf \'value = 1\\n\' > default.toml"]\n'
        )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add own.py", "--globs", "own.py")
    claimed = lifecycle.claim(repo, "T1", agent="test-author")
    assert claimed.ok, claimed.reason
    it = _item(repo)
    tree = worktrees.load_path(repo, it.worktree)
    (tree / "default.toml").write_text("value = 0\n")
    (tree / "own.py").write_text("x = 1\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "T1: item work and pin setup")
    first = api.review(repo, gate="critic", item="T1", called_from=tree)
    assert first.exit == 0, first.reason
    evidence = _item(repo).gates["critic"].evidence
    assert "default.toml" in evidence["reviewed_paths"]  # measured, but excluded from input
    assert "default.toml" in evidence.get("excluded_paths", []), sorted(evidence)

    _git(repo, "merge", "-q", "--no-edit", it.branch)
    if exclusion == "pin":
        code, out, err = run_cli(repo, "pins", "regenerate", "--only", "default")
        assert code == 0, out + err
    else:
        (repo / "default.toml").write_text("value = 1\n")
    assert (repo / "default.toml").read_text() == "value = 1\n"
    _git(repo, "add", "default.toml")
    _git(repo, "commit", "-qm", "regenerate pin on main")
    _git(tree, "merge", "-q", "--no-edit", "main")

    from ddflow.config import Config

    st = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic") == ""

    if exclusion == "glob":
        # Current config no longer excludes the old pin and newly excludes real source.
        # The recorded round, not today's knobs, decides both comparisons.
        (tree / ".ddflow" / "local").mkdir(exist_ok=True)
        (tree / ".ddflow" / "local" / "config.toml").write_text(
            '[review]\nexclude_globs = ["own.py"]\n'
        )
        (repo / "default.toml").write_text("value = 2\n")
        _git(repo, "add", "default.toml")
        _git(repo, "commit", "-qm", "regenerate excluded content after config drift")
        _git(tree, "merge", "-q", "--no-edit", "main")
        assert api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic") == ""

    (repo / "own.py").write_text("x = 2\n")
    _git(repo, "add", "own.py")
    _git(repo, "commit", "-qm", "change reviewed source on main")
    _git(tree, "merge", "-q", "--no-edit", "main")
    stale = api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic")
    assert "own.py" in stale
    assert "default.toml" not in stale
