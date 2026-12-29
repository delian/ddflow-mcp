"""A review reads the reviewed commit and the tree's edits as one moment (B-delta-review-races-base-sync):
a sync of the base that lands between the two made the base's files this item's edits."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import git_raw
from test_review_snapshot_worktree import _claim_change

from ddflow.api.review import review
from ddflow.api.review import run as RUN
from ddflow.infra.log import EventLog
from ddflow.services.review import snapshot as SNAP

QUIET = "cat >> {seen}; printf 'STATUS: NO FINDINGS\\n'"


@pytest.fixture
def item(repo, tmp_path, monkeypatch):
    """An item reviewed once, one commit of its own since, and a main that moved."""
    seen = tmp_path / "prompts.txt"
    tree = _claim_change(repo, QUIET.format(seen=seen.as_posix()))
    first = review(repo, gate="critic", item="T1", intent="x")
    assert first.data["outcome"] == "passed", first
    (tree / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_raw(tree, "commit", "-qam", "own work")
    (repo / "theirs.py").write_text("THEIRS = 1\n", encoding="utf-8")
    git_raw(repo, "add", "theirs.py")
    git_raw(repo, "commit", "-qm", "another item")
    seen.write_text("", encoding="utf-8")
    monkeypatch.setattr(SNAP.CLOCK, "sleep", lambda _s: None, raising=False)
    return tree, seen


def _during_capture(monkeypatch, act):
    """``act(n)`` runs after the reviewed head was read, before the edits are captured."""
    real, calls = RUN._capture_review_edits, []

    def capture(*a, **k):
        calls.append(1)
        act(len(calls))
        return real(*a, **k)

    monkeypatch.setattr(RUN, "_capture_review_edits", capture)
    return calls


def test_a_sync_that_lands_in_between_brings_none_of_the_bases_files(repo, item, monkeypatch):
    tree, seen = item
    calls = _during_capture(
        monkeypatch, lambda n: n == 1 and git_raw(tree, "merge", "-q", "--no-edit", "main")
    )
    out = review(repo, gate="critic", item="T1", intent="x", delta=True)
    asked = seen.read_text(encoding="utf-8")
    assert out.data["outcome"] == "passed" and "VALUE = 2" in asked, out
    assert "THEIRS" not in asked and len(calls) == 2, "taken again, once"
    last = [e for e in EventLog(repo).read_all() if e.kind == "gate.passed"][-1]
    assert last.data["evidence"]["reviewed_head"] == git_raw(tree, "rev-parse", "HEAD").strip()


def _git_file(tree: Path, name: str) -> Path:
    return Path(git_raw(tree, "rev-parse", "--path-format=absolute", "--git-path", name).strip())


@pytest.mark.parametrize("left", ["index.lock", "MERGE_HEAD"])
def test_a_tree_git_is_still_writing_is_not_reviewed(repo, item, monkeypatch, left):
    tree, seen = item
    at = _git_file(tree, left)
    at.write_text(git_raw(repo, "rev-parse", "main"), encoding="utf-8")
    out = review(repo, gate="critic", item="T1", intent="x", delta=True)
    assert out.exit == 2 and "being merged or committed" in out.reason, out
    assert seen.read_text(encoding="utf-8") == "", "no reviewer was asked"
    at.unlink()
    assert (
        review(repo, gate="critic", item="T1", intent="x", delta=True).data["outcome"] == "passed"
    )


def test_a_tree_that_never_rests_is_given_up_with_the_reason(repo, item, monkeypatch):
    tree, seen = item
    calls = _during_capture(
        monkeypatch, lambda n: git_raw(tree, "commit", "-q", "--allow-empty", "-m", f"more {n}")
    )
    out = review(repo, gate="critic", item="T1", intent="x", delta=True)
    assert out.exit == 2 and "moved" in out.reason and len(calls) == RUN._TRIES, out
    assert seen.read_text(encoding="utf-8") == ""
