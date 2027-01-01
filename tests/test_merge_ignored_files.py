"""B-merge-overwrites-ignored-file-in-primary: git merges over a file it ignores and says nothing, so landing
a branch could replace the only copy of a local file in the operator's own checkout."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_sync_command import ME, _git, _land
from test_sync_ignored_files import MINE, _base_adds, _ignoring, _put

from ddflow.api.lifecycle.sync import sync
from ddflow.config import Config
from ddflow.infra import worktree as W


def _merge(repo, wt, strategy="no-ff"):
    cfg = Config.load(repo)
    cfg.worktree.merge_strategy = strategy
    base = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return W.merge(
        repo, cfg, W.Worktree(item="T1", path=wt, branch="ddflow/T1", base=base), message="m"
    )


def _state(repo: Path) -> tuple[str, str, bool]:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all"),
        (repo / ".git/MERGE_HEAD").exists(),
    )


@pytest.mark.parametrize("strategy", ["no-ff", "squash", "ff-only"])
@pytest.mark.parametrize(
    ("mine", "added"),
    [("local.txt", "local.txt"), ("local/deep/a.txt", "local"), ("local", "local/a.txt")],
    ids=["at the path", "below it", "above it"],
)
def test_a_merge_that_would_replace_an_ignored_file_is_refused_untouched(
    repo, mine, added, strategy
):
    wt = _ignoring(repo)
    _base_adds(wt, added, "the branch's\n")
    at = _put(repo, mine)
    before = _state(repo)
    r = _merge(repo, wt, strategy)
    assert at.read_text() == MINE and _state(repo) == before
    assert not r.ok and not r.attempted
    assert mine in r.err and "ignore" in r.err and "moves and deletes nothing" in r.err


@pytest.mark.parametrize("how", ["merge", "sync"])
def test_looking_at_a_local_file_does_not_store_it_in_git(repo, how):
    """It may hold a secret: not even an object nothing points at may have its text."""
    wt = _ignoring(repo)
    here, there = (repo, wt) if how == "merge" else (wt, repo)
    _base_adds(there, "local.txt", "another text\n")
    at = _put(here, "local.txt")
    said = _merge(repo, wt).err if how == "merge" else sync(repo, item="T1", agent=ME).reason
    assert "local.txt" in said and at.read_text() == MINE
    oid = _git(repo, "hash-object", "local.txt" if how == "merge" else str(at))
    assert oid not in _git(repo, "cat-file", "--batch-all-objects", "--batch-check")


def test_an_ignored_link_stays(repo, tmp_path):
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", "the branch's\n")
    (tmp_path / "elsewhere").write_text(MINE)
    (repo / "local.txt").symlink_to(tmp_path / "elsewhere")
    assert not _merge(repo, wt).ok
    assert (repo / "local.txt").is_symlink() and (tmp_path / "elsewhere").read_text() == MINE


def test_ignored_files_that_lose_nothing_do_not_stop_a_merge(repo):
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", "the branch's\n")
    (repo / "local.txt").write_text("the branch's\n")
    other = _put(repo, "local-other.txt")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert other.read_text() == MINE


def _untracked_here_kept_there(repo) -> Path:
    """Both sides know local.txt; then one stops tracking it and keeps its own copy."""
    (repo / "local.txt").write_text("for everybody\n")
    _git(repo, "add", "local.txt")
    _git(repo, "commit", "-qm", "local.txt for everybody")
    return _ignoring(repo)


def test_a_file_this_side_stopped_tracking_does_not_come_back(repo):
    """The branch has the old file and did not touch it: a merge writes nothing there."""
    wt = _untracked_here_kept_there(repo)
    _git(repo, "rm", "-q", "--cached", "local.txt")
    _git(repo, "commit", "-qm", "local.txt is everybody's own")
    (repo / "local.txt").write_text(MINE)
    _land(wt, "src/a.py")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert (repo / "local.txt").read_text() == MINE


def test_neither_does_it_in_a_sync(repo):
    wt = _untracked_here_kept_there(repo)
    _git(wt, "rm", "-q", "--cached", "local.txt")
    _git(wt, "commit", "-qm", "local.txt is everybody's own")
    (wt / "local.txt").write_text(MINE)
    _land(repo, "src/a.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "merged", out.reason
    assert (wt / "local.txt").read_text() == MINE
