"""Bug Bci-tested-base: a ci result must be about a commit that holds the item's branch head.

`gate run <item> ci` recorded PASSED after its nested `ci run` had tested the primary's HEAD:
another identity had made (or adopted) the item's worktree, so the nested command swapped its
own directory for the primary, selected no test and passed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from helpers import commit as _commit
from helpers import git as _git
from test_ci_gate import _project

from ddflow.api import cirun as A
from ddflow.api import surf_setup as SS
from ddflow.infra import worktree as W
from ddflow.services.tree_owner import foreign_tree_owner

ROOT = Path(__file__).resolve().parents[1]


def _ddflow(cwd: Path, agent: str, *args: str):
    """The CLI from ``cwd``: no ``--repo``, which would override where the caller stands."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (A.IN_GATE_ENV, "DDFLOW_AGENT", "DDFLOW_REPO")
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    return subprocess.run(
        [sys.executable, "-m", "ddflow", "--agent", agent, "--json", *args],
        cwd=cwd, capture_output=True, text=True, check=False, env=env,
    )  # fmt: skip


def _setup(repo: Path, monkeypatch, config: str = "") -> None:
    monkeypatch.delenv(A.IN_GATE_ENV, raising=False)
    _project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[ci]\ncommand = "true"\n[gates]\ntask_pipeline = ["implement", "ci", "merge"]\n' + config
    )
    run_cli(repo, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "src/**")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1", "--globs", "w.txt")


def _taken_over(repo: Path, monkeypatch) -> Path:
    """T1's tree was adopted by ``first``, who let go; ``second`` claimed it and committed."""
    _setup(repo, monkeypatch)
    tree = repo.parent / "harness-tree"
    _git(repo, "worktree", "add", "-q", "-b", "harness", str(tree))
    for args, cwd, agent in (
        (("claim", "T1"), tree, "first"),
        (("release", "T1"), repo, "first"),
        (("claim", "T1"), repo, "second"),
    ):
        proc = _ddflow(cwd, agent, *args)
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    return tree


def _gate(repo: Path, agent: str = "second") -> dict:
    out = _ddflow(repo, agent, "show", "T1")
    return json.loads(out.stdout)["gates"].get("ci", {})


def _contains(repo: Path, head: str, tested: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", head, tested], check=False
        ).returncode
        == 0
    )


@pytest.mark.parametrize("where", ["primary", "tree"])
def test_gate_run_ci_on_a_taken_over_tree_tests_the_branch(repo, monkeypatch, where):
    tree = _taken_over(repo, monkeypatch)
    head = _git(tree, "rev-parse", "HEAD").strip()
    proc = _ddflow(repo if where == "primary" else tree, "second", "gate", "run", "T1", "ci")
    body = json.loads(proc.stdout or "{}")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    tested = body["evidence"]["ci_run"]["tested_sha"]
    assert _contains(repo, head, tested), (head, tested)


def test_the_new_holder_of_a_tree_is_not_answered_from_the_primary(repo, monkeypatch):
    """A direct `ci run` from that tree takes the tree's HEAD, not main's."""
    tree = _taken_over(repo, monkeypatch)
    head = _git(tree, "rev-parse", "HEAD").strip()
    proc = _ddflow(tree, "second", "ci", "run")
    body = json.loads(proc.stdout or "{}")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert _contains(repo, head, body["sha"]), body


def test_a_gate_whose_command_tested_something_else_is_unavailable_and_not_cached(
    repo, monkeypatch
):
    _setup(repo, monkeypatch)
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    with (repo / ".ddflow" / "config.toml").open("a") as cfg:
        cfg.write(f'[gate.ci]\ncommand = "ddflow ci run --ref {main}"\n')
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    for attempt in range(2):  # the second must not be a cached pass
        proc = _ddflow(repo, "second", "gate", "run", "T1", "ci")
        assert proc.returncode == 2, (attempt, proc.stdout, proc.stderr)
        gate = _gate(repo)
        assert gate["outcome"] == "unavailable", (attempt, gate)
        assert "does not contain" in json.dumps(gate), gate
        assert "cached from run" not in json.dumps(gate), gate


@pytest.mark.parametrize(
    ("leave", "command"),
    [
        (("switch", "-q", "-c", "other", "HEAD~1"), ("ci", "run")),
        (("switch", "-q", "-c", "other", "HEAD~1"), ("gate", "run", "T1", "ci")),
        (("checkout", "-q", "--detach", "HEAD~1"), ("gate", "run", "T1", "ci")),
    ],
)
def test_a_tree_left_behind_the_branch_is_not_a_pass(repo, monkeypatch, leave, command):
    _setup(repo, monkeypatch)
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    _git(tree, *leave)
    proc = _ddflow(tree, "second", *command)
    assert proc.returncode != 0, (proc.stdout, proc.stderr)
    assert _gate(repo).get("outcome") != "passed", _gate(repo)


def test_a_conflict_with_the_base_stays_a_failure(repo, monkeypatch):
    """A merge that never reached a tree has no tested commit: its own verdict stands."""
    _setup(repo, monkeypatch, "[worktree]\nauto_sync = false\n")  # let ci meet it
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "branch\n"}, "T1 work")
    _commit(repo, {"w.txt": "main\n"}, "main edit")
    proc = _ddflow(repo, "second", "gate", "run", "T1", "ci")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert _gate(repo)["outcome"] == "failed", _gate(repo)


@pytest.mark.parametrize(("last", "owner"), [("lease", ""), ("adoption", "b")])
def test_the_last_binding_of_a_tree_says_whose_it_is(repo, last, owner):
    """A claim's binding counts until another identity adopts the tree after it."""
    tree = repo.parent / "bound-tree"
    _git(repo, "worktree", "add", "-q", "-b", "bound", str(tree))
    stored = W.store_path(repo, tree.resolve())
    events = [
        SimpleNamespace(kind="worktree.adopted", agent="b", data={"path": stored}),
        SimpleNamespace(kind="lease.acquired", agent="a", data={"worktree": stored}),
    ]
    if last == "adoption":
        events.reverse()
    assert foreign_tree_owner(repo, tree, "a", events) == owner


@pytest.mark.parametrize("named", ["primary", "tree"])
def test_in_a_gate_the_cwd_replaces_only_the_primary(repo, monkeypatch, named):
    """The gate's own tree wins over the swap to the primary, not over a named linked tree."""
    one, two = repo.parent / "one", repo.parent / "two"
    for tree in (one, two):
        _git(repo, "worktree", "add", "-q", "-b", tree.name, str(tree))
    monkeypatch.setenv(A.IN_GATE_ENV, "integration")
    monkeypatch.chdir(one)
    called_from = repo if named == "primary" else two
    got = SS.caller_tree(repo, called_from, named == "primary", "a", [])
    assert got.resolve() == (one if named == "primary" else two).resolve()


def test_a_gate_command_that_moves_head_is_judged_by_the_head_it_started_on(repo, monkeypatch):
    _setup(repo, monkeypatch)
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    with (repo / ".ddflow" / "config.toml").open("a") as cfg:
        cfg.write(f'[gate.ci]\ncommand = "git checkout -q --detach {main} && ddflow ci run"\n')
    assert _ddflow(repo, "second", "claim", "T1").returncode == 0
    tree = Path(json.loads(_ddflow(repo, "second", "show", "T1").stdout)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    proc = _ddflow(repo, "second", "gate", "run", "T1", "ci")
    assert proc.returncode != 0, (proc.stdout, proc.stderr)
    assert _gate(repo).get("outcome") != "passed", _gate(repo)
