"""B5ca5c279af: a claim that binds no tree is not a rework of a merged item.

A re-claim of an item that had already merged and was not yet completed wrote `item.reworked`,
which clears `merged_sha` and every gate outcome, so `complete` then refused with 'gate(s) never run'.
That is right for a claim that binds a tree for NEW work; `claim --no-worktree` (a lease taken for
bookkeeping, for example to commit in a worktree it names) can produce no new commits for the item,
so it must leave the merge and its gates alone."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.core.model import fold
from ddflow.infra.log import EventLog


@pytest.fixture(autouse=True)
def _a_person_records_by_hand(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)


def _merged_not_completed(repo: Path) -> str:
    """T1 claimed, one commit, a recorded gate, merged: `merged_sha` is set, T1 is not DONE."""
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "t.txt").write_text("x\n")
    _git(tree, "add", ".")
    _git(tree, "commit", "-qm", "work")
    args = ("gate", "record", "T1", "implement", "--outcome", "passed", "--evidence", "e")
    assert run_cli(repo, *args)[0] == 0
    assert run_cli(repo, "merge", "T1")[0] == 0
    sha = _item(repo).merged_sha
    assert sha and _item(repo).gate_outcome("implement") == "passed"
    return sha


def _item(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"]


def test_a_no_worktree_reclaim_keeps_the_merge_and_its_gates(repo):
    sha = _merged_not_completed(repo)
    code, out, err = run_cli(repo, "--json", "claim", "T1", "--no-worktree")
    assert code == 0, out + err
    it = _item(repo)
    assert it.merged_sha == sha, "the merge still stands"
    assert it.gate_outcome("implement") == "passed", "the recorded gate outcome survives"
    assert "item.reworked" not in [e.kind for e in EventLog(repo).read_all()]


def test_the_kept_gates_let_the_item_complete_after_the_bookkeeping_claim(repo):
    _merged_not_completed(repo)
    assert run_cli(repo, "claim", "T1", "--no-worktree")[0] == 0
    assert run_cli(repo, "release", "T1")[0] == 0
    status = run_cli(repo, "gate", "status", "T1")[1]
    assert "[x] implement" in status, status


def test_a_re_claim_that_binds_a_tree_is_still_a_rework(repo):
    """The designed reopening (B-rework-of-merged-item-keeps-stale-merge) is unchanged."""
    _merged_not_completed(repo)
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, out + err
    it = _item(repo)
    assert it.merged_sha == "" and it.gate_outcome("implement") != "passed"
    assert it.reopened_merge, "the prior landing is kept for the gates that accept it"
