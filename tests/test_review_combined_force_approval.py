"""Regression tests for bug Bea2c015b5e."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

GATES = "rubber_duck,critic"


def _setup(repo: Path, tmp_path: Path) -> Path:
    seen = tmp_path / "reviewer-calls"
    reviewer = tmp_path / "fake-reviewer"
    reviewer.write_text(
        f"#!/bin/sh\ncat >/dev/null\nprintf 'call\\n' >> '{seen}'\necho 'STATUS: NO FINDINGS'\n"
    )
    reviewer.chmod(reviewer.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        "[review]\nmax_rounds = 1\ncombined_under_lines = 1\n"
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


def test_combined_forced_round_spends_one_approval_for_all_gates(repo, tmp_path):
    """Bea2c015b5e: one forced combined round must not ask for a second approval."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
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
    assert seen.read_text().count("call") == calls_before + 2
    it = _item(repo)
    for gate in GATES.split(","):
        evidence = it.gates[gate].evidence
        assert evidence["rounds"] == 2
        assert approval in evidence["budget_forced"]


def test_pin_only_merge_keeps_review_fresh(repo, tmp_path, monkeypatch):
    """Bea2c015b5e: a pin brought in by merging main was never review-covered content."""
    run_cli(repo, "init")
    pins = repo / ".ddflow" / "pins.toml"
    pins.write_text(
        '[[pin]]\nname = "default"\nfiles = ["default.toml"]\ncheck = ["true"]\nregen = ["true"]\n'
    )
    (repo / "default.toml").write_text("value = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pin setup")
    tree = tmp_path / "item"
    _git(repo, "worktree", "add", "-q", "-b", "feat", str(tree))
    (tree / "own.py").write_text("x = 1\n")
    _git(tree, "add", "own.py")
    _git(tree, "commit", "-qm", "item work")

    from ddflow.config import Config
    from ddflow.services.gates import evidence as GE
    from ddflow.services.gates.reviewed_paths import path_snapshot

    rec = NS(
        outcome="passed",
        evidence={
            "review_kind": "full",
            "tree_sha": GE.tree_identity(tree),
            "source_tree": GE.source_tree(tree),
            "reviewed_paths": path_snapshot(tree, ["own.py"]),
        },
    )
    it = NS(
        id="T1",
        kind="task",
        base="main",
        branch="feat",
        worktree=str(tree),
        merged_sha="",
        landed_after="",
        landed_before="",
        pr=None,
        gates={"critic": rec},
        runs_of=lambda _gate: [rec],
    )
    st = NS(items={"T1": it})
    monkeypatch.setattr(api.triaging, "item_tree", lambda *_a, **_k: (tree, ""))

    (repo / "default.toml").write_text("value = 1\n")
    _git(repo, "add", "default.toml")
    _git(repo, "commit", "-qm", "regenerate pin on main")
    _git(tree, "merge", "-q", "--no-edit", "main")

    assert api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic") == ""
