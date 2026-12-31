"""Be03a28319a: a merge repeated after it landed says so, and names `complete`.

The first reply can be lost (the MCP worker died, the shell was cut) although the merge landed.
The retry used to answer "claimed without a worktree ... name the branch", about an item that
had a worktree until its own landing removed it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git


@pytest.fixture
def landed(repo, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    git(repo, "add", ".ddflow")
    git(repo, "commit", "-qm", "chore: adopt")
    assert _merge_new(repo, "T1")[0] == 0
    return repo


def _tree(repo: Path, name: str) -> Path:
    assert run_cli(repo, "task", "add", name, "--title", f"{name} fixture")[0] == 0
    code, out, err = run_cli(repo, "--json", "claim", name)
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / f"{name}.py").write_text(f"{name}\n")
    git(tree, "add", f"{name}.py")
    git(tree, "commit", "-qm", f"feat: {name}")
    return tree


def _merge_new(repo: Path, name: str):
    _tree(repo, name)
    return run_cli(repo, "merge", name)


def test_a_repeated_merge_says_it_landed_and_names_complete(landed):
    head = git(landed, "rev-parse", "HEAD")
    code, out, err = run_cli(landed, "merge", "T1")
    assert code == 2, "nothing to do, which is neither a failure nor a second landing"
    assert "already merged into main as " in out + err and "ddflow complete T1" in out + err
    assert "without a worktree" not in out + err
    assert git(landed, "rev-parse", "HEAD") == head


def test_the_same_from_inside_another_items_worktree(landed, monkeypatch):
    other = _tree(landed, "T2")
    from ddflow.api import lifecycle as LC

    out = LC.merge(landed, "T1", called_from=other)
    assert out.exit == 2 and "already merged" in out.reason, out.reason


def test_an_item_never_merged_is_still_asked_for_its_branch(landed):
    assert run_cli(landed, "task", "add", "T3", "--title", "T3 fixture")[0] == 0
    assert run_cli(landed, "claim", "T3", "--no-worktree")[0] == 0
    code, out, err = run_cli(landed, "merge", "T3")
    assert code == 3 and "Name the branch" in out + err


def test_a_named_branch_still_lands_after_a_first_merge(landed):
    git(landed, "checkout", "-q", "-b", "more")
    (landed / "more.py").write_text("more\n")
    git(landed, "add", "more.py")
    git(landed, "commit", "-qm", "more")
    git(landed, "checkout", "-q", "main")
    code, out, err = run_cli(landed, "merge", "T1", "--branch", "more")
    assert code == 0, out + err
    assert git(landed, "show", "main:more.py") == "more"


@pytest.mark.parametrize("strategy", ["no-ff", "squash"])
def test_a_repeated_merge_of_a_named_branch_says_the_same(landed, strategy):
    """An item without a worktree of its own: the very same command again, its reply was lost."""
    assert run_cli(landed, "config", "--set", "worktree.merge_strategy", strategy)[0] == 0
    git(landed, "commit", "-qam", "config", "--allow-empty")
    assert run_cli(landed, "task", "add", "T4", "--title", "T4 fixture")[0] == 0
    assert run_cli(landed, "claim", "T4", "--no-worktree")[0] == 0
    git(landed, "checkout", "-q", "-b", "feature")
    (landed / "feature.py").write_text("feature\n")
    git(landed, "add", "feature.py")
    git(landed, "commit", "-qm", "feature")
    git(landed, "checkout", "-q", "main")
    assert run_cli(landed, "merge", "T4", "--branch", "feature")[0] == 0
    head = git(landed, "rev-parse", "main")
    code, out, err = run_cli(landed, "merge", "T4", "--branch", "feature")
    assert code == 2 and "already merged into main as " in out + err
    assert "ddflow complete T4" in out + err
    assert git(landed, "rev-parse", "main") == head
    git(landed, "checkout", "-q", "feature")  # and more work on that branch still lands
    (landed / "later.py").write_text("later\n")
    git(landed, "add", "later.py")
    git(landed, "commit", "-qm", "later")
    git(landed, "checkout", "-q", "main")
    code, out, err = run_cli(landed, "merge", "T4", "--branch", "feature")
    assert code == 0, out + err
    assert git(landed, "show", "main:later.py") == "later"


def test_a_branch_with_nothing_new_is_no_landing_of_an_item_never_merged(landed):
    assert run_cli(landed, "task", "add", "T5", "--title", "T5 fixture")[0] == 0
    assert run_cli(landed, "claim", "T5", "--no-worktree")[0] == 0
    git(landed, "branch", "empty")
    code, out, err = run_cli(landed, "merge", "T5", "--branch", "empty")
    assert code == 2 and "has nothing 'main' lacks" in out + err
    assert "already merged" not in out + err


@pytest.mark.parametrize("strategy", ["no-ff", "squash"])
def test_an_item_that_kept_its_worktree_gets_the_same_answer(landed, strategy):
    assert run_cli(landed, "config", "--set", "worktree.merge_strategy", strategy)[0] == 0
    git(landed, "commit", "-qam", "config", "--allow-empty")
    tree = _tree(landed, "T6")
    assert run_cli(landed, "merge", "T6", "--keep")[0] == 0
    assert tree.is_dir()
    code, out, err = run_cli(landed, "merge", "T6", "--keep")
    assert code == 2 and "already merged into main as " in out + err, out + err


def test_a_landing_the_target_no_longer_holds_is_not_called_merged(landed):
    """The target was moved back since, or is another one: the branch has to land again."""
    assert run_cli(landed, "config", "--set", "worktree.merge_strategy", "squash")[0] == 0
    git(landed, "commit", "-qam", "config", "--allow-empty")
    before = git(landed, "rev-parse", "main")
    assert run_cli(landed, "task", "add", "T7", "--title", "T7 fixture")[0] == 0
    assert run_cli(landed, "claim", "T7", "--no-worktree")[0] == 0
    git(landed, "checkout", "-q", "-b", "feature")
    (landed / "feature.py").write_text("feature\n")
    git(landed, "add", "feature.py")
    git(landed, "commit", "-qm", "feature")
    git(landed, "checkout", "-q", "main")
    assert run_cli(landed, "merge", "T7", "--branch", "feature")[0] == 0
    git(landed, "branch", "older", before)
    from ddflow.api.lifecycle import merge_target as MT
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    it = fold(EventLog(landed).read_all(), strict=False).items["T7"]
    assert MT._landed_before(landed, it, "feature", "main")
    assert not MT._landed_before(landed, it, "feature", "older")


def _landed_from_borrowed_branch_then_more(repo: Path, strategy: str) -> None:
    """T8, claimed without a worktree, lands `feature`; a commit follows on that branch."""
    assert run_cli(repo, "config", "--set", "worktree.merge_strategy", strategy)[0] == 0
    git(repo, "commit", "-qam", "config", "--allow-empty")
    assert run_cli(repo, "task", "add", "T8", "--title", "T8 fixture")[0] == 0
    assert run_cli(repo, "claim", "T8", "--no-worktree")[0] == 0
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.py").write_text("one\n")
    git(repo, "add", "feature.py")
    git(repo, "commit", "-qm", "one")
    git(repo, "checkout", "-q", "main")
    assert run_cli(repo, "merge", "T8", "--branch", "feature")[0] == 0
    git(repo, "checkout", "-q", "feature")
    (repo / "second.py").write_text("two\n")
    git(repo, "add", "second.py")
    git(repo, "commit", "-qm", "two")
    git(repo, "checkout", "-q", "main")


def _shown(repo: Path) -> dict:
    code, out, err = run_cli(repo, "--json", "show", "T8")
    assert code == 0, out + err
    return json.loads(out)


def _compact(repo: Path) -> dict:
    code, out, err = run_cli(repo, "--json", "show", "T8", "--compact")
    assert code == 0, out + err
    return json.loads(out)["items"][0]


@pytest.mark.parametrize("strategy", ["no-ff", "squash"])
def test_a_commit_made_after_the_landing_is_never_called_landed(landed, strategy):
    """B-merge-says-landed-while-branch-has-new-commits."""
    _landed_from_borrowed_branch_then_more(landed, strategy)
    head = git(landed, "rev-parse", "main")
    code, out, err = run_cli(landed, "merge", "T8")
    assert code == 3 and "--branch feature" in out + err, out + err
    assert "already merged" not in out + err
    assert git(landed, "rev-parse", "main") == head
    code, out, err = run_cli(landed, "complete", "T8", "--check")
    assert "branch feature has commits not merged into main" in out + err, out + err
    assert "feature" in _shown(landed)["unlanded"]
    assert "not merged into main" in run_cli(landed, "show", "T8")[1]
    assert _compact(landed)["landed"] == ""


@pytest.mark.parametrize("strategy", ["no-ff", "squash"])
def test_a_borrowed_branch_with_nothing_new_is_landed(landed, strategy):
    _landed_from_borrowed_branch_then_more(landed, strategy)
    assert run_cli(landed, "merge", "T8", "--branch", "feature")[0] == 0
    code, out, err = run_cli(landed, "merge", "T8")
    assert code == 2 and "already merged" in out + err, out + err
    code, out, err = run_cli(landed, "complete", "T8", "--check")
    assert "commits not merged into" not in out + err, out + err
    assert not _shown(landed).get("unlanded") and _compact(landed)["landed"]
