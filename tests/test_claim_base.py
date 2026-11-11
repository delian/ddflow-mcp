"""GR-claim-base: a claim resolves its base freshly and refuses an unrelated or stale one.

After a history rewrite an existing task branch can share no ancestry with main (or sit far
behind it); a claim that rebuilt a tree on it left the agent to cherry-pick by hand. The
claim must say exactly what to do, and name how far behind a branch with its own work is.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from conftest import run_cli

from ddflow import config as C
from ddflow.infra import git as G
from ddflow.infra import worktree as W


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True
    ).stdout.strip()


def _ready(repo: Path) -> None:
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")


def _unrelated_branch(repo: Path) -> None:
    """A `ddflow/T1` branch with its own root commit: no merge-base with main."""
    _git(repo, "checkout", "-q", "--orphan", "ddflow/T1")
    _git(repo, "rm", "-rfq", ".")
    (repo / "x.txt").write_text("other history\n")
    _git(repo, "add", "x.txt")
    _git(repo, "commit", "-qm", "other root")
    _git(repo, "checkout", "-q", "main")


def _behind_branch(repo: Path, behind: int, ahead: int) -> None:
    _git(repo, "branch", "ddflow/T1")
    if ahead:
        _git(repo, "checkout", "-q", "ddflow/T1")
        (repo / "mine.txt").write_text("mine\n")
        _git(repo, "add", "mine.txt")
        _git(repo, "commit", "-qm", "branch work")
        _git(repo, "checkout", "-q", "main")
    for i in range(behind):
        (repo / f"m{i}.txt").write_text("main\n")
        _git(repo, "add", f"m{i}.txt")
        _git(repo, "commit", "-qm", f"main {i}")


def test_create_refuses_a_branch_sharing_no_history_with_base(repo):
    _ready(repo)
    _unrelated_branch(repo)

    with pytest.raises(G.GitError) as e:
        W.create(repo, C.Config.load(repo), "T1", base="main", branch="ddflow/T1")

    msg = str(e.value)
    assert "no history in common" in msg
    assert "ddflow/T1" in msg and "main" in msg
    assert "git branch -m" in msg  # what to do, not just that it failed
    # Nothing was created on the refused base.
    assert not (repo / ".ddflow" / "worktrees" / "T1").exists()


def test_claim_command_refuses_an_unrelated_branch_with_the_remedy(repo):
    _ready(repo)
    _unrelated_branch(repo)

    code, out, err = run_cli(repo, "claim", "T1")

    assert code != 0
    assert "no history in common" in (out + err)
    assert "git branch -m" in (out + err) and "cherry-pick" in (out + err)


def test_an_unresolvable_base_is_not_reported_as_unrelated_history(repo):
    from ddflow.infra.worktree import _basecheck as B

    _ready(repo)
    _behind_branch(repo, behind=0, ahead=1)

    assert B.unrelated(repo, "ddflow/T1", "no-such-ref") == ""
    assert "could not count" in B.behind_note(repo, "ddflow/T1", "no-such-ref")


def test_a_branch_behind_base_with_work_of_its_own_says_how_far(repo):
    _ready(repo)
    _behind_branch(repo, behind=3, ahead=1)

    wt = W.create(repo, C.Config.load(repo), "T1", base="main", branch="ddflow/T1")

    assert "3 commit" in wt.sync_note and "behind" in wt.sync_note, wt.sync_note


def test_a_fresh_branch_carries_no_base_note(repo):
    _ready(repo)

    wt = W.create(repo, C.Config.load(repo), "T1", base="main", branch="ddflow/T1")

    assert wt.sync_note == ""


def test_a_failed_count_is_said_not_reported_as_not_behind(repo, monkeypatch):
    from ddflow.infra.worktree import _basecheck as B

    monkeypatch.setattr(B, "_count", lambda root, spec: None)

    assert "could not count" in B.behind_note(repo, "ddflow/T1", "main")
