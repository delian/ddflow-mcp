"""Bug B1adf7e7178: `gate run <item> ci` from a directory that is not the item's worktree
must test the item's branch (and say which tree and sha it tested), never main's tree."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import commit as _commit
from helpers import git as _git
from test_ci_gate import (
    _item_with_ci,
    fake_precommit,  # noqa: F401
)

ROOT = Path(__file__).resolve().parents[1]


def _gate_run_in(cwd: Path, repo: Path, item: str, agent: str):
    return subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", agent, "--json",
         "gate", "run", item, "ci"],
        cwd=cwd, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )  # fmt: skip


@pytest.mark.parametrize("where", ["primary", "elsewhere"])
def test_gate_run_ci_from_another_tree_tests_the_items_sha(repo, monkeypatch, where):
    _item_with_ci(repo, monkeypatch, agent="holder-w")
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")  # the distinguishing change
    item_sha = _git(tree, "rev-parse", "HEAD").strip()
    main_sha = _git(repo, "rev-parse", "HEAD").strip()
    assert item_sha != main_sha
    cwd = repo
    if where == "elsewhere":
        cwd = repo.parent / "elsewhere"
        cwd.mkdir()
    proc = _gate_run_in(cwd, repo, "T1", "holder-w")
    body = json.loads(proc.stdout or "{}")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    ev = body.get("evidence", {})
    ran = ev.get("ran_in") or {}
    assert ran.get("head") == item_sha and ran.get("matches_item") is True, ran
    assert ran.get("tree"), ran  # which tree was tested is on the evidence


def test_a_gate_in_a_tree_that_is_not_the_items_is_refused_naming_its_worktree(repo, monkeypatch):
    from types import SimpleNamespace

    from ddflow.api._base import _load
    from ddflow.api.gates import _run as GR

    _item_with_ci(repo, monkeypatch, agent="holder-w")
    it = _load(repo, "x")[2].items["T1"]
    gdef = SimpleNamespace(id="ci", cwd="worktree")
    other = repo.parent / "other-tree"
    other.mkdir()
    refused = GR._refuse_foreign_tree(repo, it, gdef, other)
    assert refused is not None and not refused.ok
    own = Path(json.loads(run_cli(repo, "--json", "show", "T1")[1])["worktree"])
    own = own if own.is_absolute() else repo / own
    assert "not its worktree" in refused.reason and "T1" in refused.reason, refused
    assert str(own) in refused.reason, refused  # it names the worktree to run from
    assert GR._refuse_foreign_tree(repo, it, gdef, own) is None
    # a gate that runs in the primary on purpose is not judged
    assert GR._refuse_foreign_tree(repo, it, SimpleNamespace(id="x", cwd="repo"), repo) is None


def test_gate_run_refuses_end_to_end_when_the_resolved_tree_is_foreign(repo, monkeypatch):
    """The refusal is wired into `run`: were the tree resolution ever to hand a gate another
    tree, `gate run` refuses before starting (and records nothing) instead of testing it."""
    from ddflow.api.gates import _run as GR

    _item_with_ci(repo, monkeypatch, agent="holder-w")
    other = repo.parent / "foreign-tree"
    other.mkdir()
    monkeypatch.setattr(GR, "_where_to_run", lambda *a, **k: (other, ""))
    out = GR.run(repo, "T1", "ci", agent="holder-w")
    assert out.exit == 3 and "not its worktree" in out.reason, out
    gate = json.loads(run_cli(repo, "--json", "show", "T1")[1])["gates"].get("ci", {})
    assert not gate.get("outcome"), gate


def test_a_subdirectory_of_the_items_worktree_is_its_tree_and_a_moved_head_is_refused(
    repo, monkeypatch
):
    from types import SimpleNamespace

    from ddflow.api._base import _load
    from ddflow.api.gates import _run as GR

    _item_with_ci(repo, monkeypatch, agent="holder-w")
    it = _load(repo, "x")[2].items["T1"]
    own = Path(json.loads(run_cli(repo, "--json", "show", "T1")[1])["worktree"])
    own = own if own.is_absolute() else repo / own
    gdef = SimpleNamespace(id="ci", cwd="worktree")
    sub = own / "sub"
    sub.mkdir()
    assert GR._refuse_foreign_tree(repo, it, gdef, sub) is None
    _commit(own, {"w.txt": "w\n"}, "T1 work")
    _git(own, "checkout", "-q", "--detach", "HEAD~1")  # the tree now sits off the item's branch
    refused = GR._refuse_foreign_tree(repo, it, gdef, own)
    assert refused is not None and "not at the item's branch" in refused.reason, refused


def test_an_item_branch_that_no_longer_resolves_is_refused_not_skipped(repo, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from ddflow.api._base import _load
    from ddflow.api.gates import _run as GR

    _item_with_ci(repo, monkeypatch, agent="holder-w")
    it = _load(repo, "x")[2].items["T1"]
    own = Path(json.loads(run_cli(repo, "--json", "show", "T1")[1])["worktree"])
    own = own if own.is_absolute() else repo / own
    gone = replace(it, branch="ddflow/no-such-branch")
    refused = GR._refuse_foreign_tree(repo, gone, SimpleNamespace(id="ci", cwd="worktree"), own)
    assert refused is not None and "does not resolve" in refused.reason, refused
