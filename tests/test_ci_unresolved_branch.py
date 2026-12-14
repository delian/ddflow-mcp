"""Bug B-ci-branch-guard-skips-unresolved-branch: a ci run for an item whose recorded branch
git cannot resolve verified nothing about that branch, so it is never a pass."""

from __future__ import annotations

import json
from pathlib import Path

from helpers import commit as _commit
from helpers import git as _git
from test_ci_tested_head import _ddflow, _gate, _setup


def _branch_gone(repo: Path, monkeypatch) -> Path:
    """T1's tree stands detached on the work, and the branch the item records is deleted."""
    _setup(repo, monkeypatch)
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    branch = _git(tree, "branch", "--show-current").strip()
    _git(tree, "checkout", "-q", "--detach")
    _git(repo, "branch", "-q", "-D", branch)
    return tree


def test_a_gate_run_in_the_items_tree_is_refused(repo, monkeypatch):
    tree = _branch_gone(repo, monkeypatch)
    proc = _ddflow(tree, "second", "gate", "run", "T1", "ci")
    assert proc.returncode == 3, (proc.stdout, proc.stderr)
    assert not _gate(repo), _gate(repo)


def test_an_unresolved_branch_is_not_a_pass(repo, monkeypatch):
    tree = _branch_gone(repo, monkeypatch)
    proc = _ddflow(tree, "second", "ci", "run")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert "cannot be resolved" in json.dumps(gate), gate


def test_a_gate_run_in_the_primary_is_not_a_pass_either(repo, monkeypatch):
    """`[gate.ci].cwd = "repo"` skips the own-tree refusal, so the guard itself must hold."""
    _branch_gone(repo, monkeypatch)
    with (repo / ".ddflow" / "config.toml").open("a") as cfg:
        cfg.write('[gate.ci]\ncommand = "true"\ncwd = "repo"\n')
    proc = _ddflow(repo, "second", "gate", "run", "T1", "ci")
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert "cannot be resolved" in json.dumps(gate), gate
