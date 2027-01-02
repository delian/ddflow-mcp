"""A re-run merge records the commit that landed the branch, not main's tip
(B-rerun-merge-records-main-tip-as-landing).

Trial 19: the change landed as 45aa4ef25b; after a re-claim and a sync of the branch onto main,
a second merge recorded 08f90a069a, an unrelated event commit that was main's tip by then.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git

from ddflow.infra.log import EventLog


def _tree(repo: Path, name: str) -> Path:
    code, out, err = run_cli(repo, "--json", "claim", name)
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def _commit(tree: Path, name: str, text: str) -> None:
    (tree / name).write_text(text)
    git(tree, "add", name)
    git(tree, "commit", "-qm", f"edit {name}")


@pytest.fixture
def item(tmp_path, monkeypatch) -> tuple[Path, Path]:
    """A claimed item with one commit of its own on its branch."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    repo = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "t", "--globs", "a.py"]
    )
    git(repo, "add", ".ddflow")
    git(repo, "commit", "-qm", "chore: adopt", "--allow-empty")
    tree = _tree(repo, "T1")
    _commit(tree, "a.py", "a = 1\n")
    return repo, tree


def _recorded(repo: Path) -> list[str]:
    return [
        e.data["sha"] for e in EventLog(repo, "reader").read_all() if e.kind == "worktree.merged"
    ]


@pytest.mark.parametrize("how", ["--no-ff", "--ff-only"])
def test_a_merge_taken_up_after_main_moved_names_its_own_landing(item, how):
    repo = item[0]
    git(repo, "merge", "-q", how, "--no-edit", "ddflow/T1")  # landed; the record died
    landed = git(repo, "rev-parse", "HEAD")
    _commit(repo, "later.txt", "unrelated\n")

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 0 and "recorded by a re-run" in out + err, out + err
    assert _recorded(repo) == [landed]


@pytest.mark.parametrize("others", ["later.txt", "a.py"], ids=["elsewhere", "the item's file"])
def test_after_a_re_claim_and_a_sync_it_names_the_first_landing(item, others):
    repo = item[0]
    code, out, err = run_cli(repo, "merge", "T1")
    assert code == 0, out + err
    (first,) = _recorded(repo)
    git(repo, "commit", "-qam", "events", "--allow-empty")
    tree = _tree(repo, "T1")  # the advised re-claim: the landed item is reworked
    _commit(repo, others, "somebody else's, committed on main\n")
    git(tree, "merge", "-q", "--no-edit", "main")  # the branch now ends on main's own commit

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 0, out + err
    assert _recorded(repo)[-1] == first, (_recorded(repo), git(repo, "log", "--oneline", "-5"))
    assert first[:12] in out + err


def test_new_work_landed_after_a_re_claim_is_its_own_landing(item):
    repo = item[0]
    assert run_cli(repo, "merge", "T1")[0] == 0
    git(repo, "commit", "-qam", "events", "--allow-empty")
    tree = _tree(repo, "T1")
    git(tree, "merge", "-q", "--no-edit", "main")
    _commit(tree, "a.py", "a = 2\n")
    git(repo, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    landed = git(repo, "rev-parse", "HEAD")
    _commit(repo, "later.txt", "unrelated\n")

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 0, out + err
    assert _recorded(repo)[-1] == landed


def test_rebased_work_landed_after_a_re_claim_is_its_own_landing(item):
    """A rebase gives the branch's commits new ids: its reflog still holds that it made them."""
    repo = item[0]
    assert run_cli(repo, "merge", "T1")[0] == 0
    git(repo, "commit", "-qam", "events", "--allow-empty")
    tree = _tree(repo, "T1")
    _commit(tree, "a.py", "a = 2\n")
    _commit(repo, "later.txt", "unrelated\n")
    git(tree, "rebase", "-q", "main")
    git(repo, "merge", "-q", "--ff-only", git(tree, "rev-parse", "HEAD"))
    landed = git(repo, "rev-parse", "HEAD")
    _commit(repo, "after.txt", "unrelated\n")

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 0, out + err
    assert _recorded(repo)[-1] == landed


def test_with_no_reflog_left_the_merge_is_refused_and_records_nothing_new(item):
    """`merge` cannot tell which commits the branch made, and says so before recording."""
    repo = item[0]
    assert run_cli(repo, "merge", "T1")[0] == 0
    (first,) = _recorded(repo)
    git(repo, "commit", "-qam", "events", "--allow-empty")
    tree = _tree(repo, "T1")
    _commit(repo, "a.py", "somebody else's\n")
    git(tree, "merge", "-q", "--no-edit", "main")
    git(repo, "reflog", "expire", "--expire=now", "--all")

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 3 and "no reflog" in out + err, out + err
    assert _recorded(repo) == [first]


def test_a_commit_a_rebase_dropped_is_no_new_work(item):
    repo = item[0]
    assert run_cli(repo, "merge", "T1")[0] == 0
    (first,) = _recorded(repo)
    git(repo, "commit", "-qam", "events", "--allow-empty")
    tree = _tree(repo, "T1")
    _commit(tree, "a.py", "a = 3\n")
    _commit(repo, "later.txt", "unrelated\n")
    git(tree, "rebase", "-q", "--onto", "main", "HEAD")  # nothing is replayed: the commit is gone

    code, out, err = run_cli(repo, "merge", "T1")

    assert code == 0, out + err
    assert _recorded(repo)[-1] == first
