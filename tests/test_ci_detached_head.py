"""Bug B-ci-run-detached-head-tests-main: `ci run` from a DETACHED worktree tests that tree's
HEAD, never the primary's."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import commit as _commit
from helpers import git as _git
from test_ci_tested_head import _ddflow, _gate, _setup

from ddflow.api import cirun as A
from ddflow.infra import worktree as W


def _detached(repo: Path, monkeypatch) -> tuple[Path, str]:
    """A linked tree of no item, detached, one commit ahead of main."""
    _setup(repo, monkeypatch)
    tree = repo.parent / "detached-tree"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    _commit(tree, {"sub/w.txt": "w\n"}, "detached work")
    head = _git(tree, "rev-parse", "HEAD").strip()
    assert head != _git(repo, "rev-parse", "HEAD").strip()
    return tree, head


@pytest.mark.parametrize("args", [("--ref", "HEAD"), ()])
@pytest.mark.parametrize("sub", ["", "sub"])
def test_a_detached_tree_is_tested_at_its_own_head(repo, monkeypatch, args, sub):
    tree, head = _detached(repo, monkeypatch)
    proc = _ddflow(tree / sub, "a", "ci", "run", *args)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout)["sha"] == head, proc.stdout


@pytest.mark.parametrize("ref", ["HEAD", ""])
def test_the_tool_tests_the_detached_tree_it_was_called_from(repo, monkeypatch, ref):
    tree, head = _detached(repo, monkeypatch)
    out = A.ci_tool(repo, action="run", ref=ref, agent="a", called_from=tree)
    assert out.exit == 0, (out.reason, out.data)
    assert out.data["sha"] == head, out.data


def test_a_tree_whose_head_cannot_be_read_is_not_answered_from_the_primary(repo, monkeypatch):
    tree, _ = _detached(repo, monkeypatch)
    _git(tree, "symbolic-ref", "HEAD", "refs/heads/unborn")
    out = A.ci_tool(repo, action="run", ref="HEAD", agent="a", called_from=tree)
    assert out.exit == 2, (out.exit, out.reason, out.data)
    assert out.data["status"] == "unavailable", out.data


def test_another_repository_is_not_the_callers_tree(repo, monkeypatch):
    """A repository nested in (or beside) this one has no commit of it to test."""
    _setup(repo, monkeypatch)
    other = repo / "vendor"
    _git(repo, "init", "-q", str(other))
    _commit(other, {"o.txt": "o\n"}, "other work")
    out = A.ci_tool(repo, action="run", ref="HEAD", agent="a", called_from=other)
    assert out.exit == 0, (out.reason, out.data)
    assert out.data["sha"] == _git(repo, "rev-parse", "HEAD").strip(), out.data


def test_a_tree_git_cannot_open_is_not_answered_from_the_primary(repo, monkeypatch):
    tree, _ = _detached(repo, monkeypatch)
    (tree / ".git").write_text("gitdir: /nowhere\n")
    out = A.ci_tool(repo, action="run", ref="HEAD", agent="a", called_from=tree / "sub")
    assert out.exit == 2, (out.exit, out.reason, out.data)
    assert out.data["status"] == "unavailable", out.data


@pytest.mark.parametrize("args", [("--ref", "HEAD"), ()])
@pytest.mark.parametrize(("at", "outcome"), [("HEAD", "passed"), ("HEAD~1", "unavailable")])
def test_an_items_own_detached_tree_keeps_its_head_and_is_held_to_the_branch(
    repo, monkeypatch, args, at, outcome
):
    _setup(repo, monkeypatch)
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    _git(tree, "checkout", "-q", "--detach", at)
    head = _git(tree, "rev-parse", "HEAD").strip()
    proc = _ddflow(tree, "second", "ci", "run", *args)
    body = json.loads(proc.stdout)
    assert body["sha"] == head, body
    assert _gate(repo).get("outcome") == outcome, (_gate(repo), body)


def test_an_unreadable_tree_registry_is_not_answered_from_the_primary(repo, monkeypatch):
    tree, _ = _detached(repo, monkeypatch)
    (tree / ".git").write_text("gitdir: /nowhere\n")
    monkeypatch.setattr(W, "list_worktrees", lambda _repo: [])
    out = A.ci_tool(repo, action="run", ref="HEAD", agent="a", called_from=tree)
    assert out.exit == 2, (out.exit, out.reason, out.data)


def test_another_repository_at_an_items_path_is_not_that_item(repo, monkeypatch):
    _setup(repo, monkeypatch)
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    tree.rename(tree.with_name("moved"))
    _git(repo, "init", "-q", str(tree))
    _commit(tree, {"o.txt": "o\n"}, "other work")
    out = A.ci_tool(repo, action="run", ref="HEAD", agent="second", called_from=tree)
    assert "recorded" not in out.data, out.data
    assert not _gate(repo), _gate(repo)
