"""B-merge-queue-overwrites-ignored-file: the merge queue merges the base into the item's own worktree, and
git merges over a file it ignores and says nothing."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_sync_command import _git, _land
from test_sync_ignored_files import MINE, _base_adds, _ignoring, _put

from ddflow.api import mergequeue_run as MR
from ddflow.config import Config
from ddflow.infra import worktree as W


def _bring_in(repo: Path, wt: Path) -> str:
    base = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    tree = W.Worktree(item="T1", path=wt, branch="ddflow/T1", base=base)
    return MR._bring_in_base(repo, Config.load(repo), tree)


@pytest.mark.parametrize(
    ("mine", "added"),
    [("local.txt", "local.txt"), ("local/deep/a.txt", "local"), ("local", "local/a.txt")],
    ids=["at the path", "below it", "above it"],
)
def test_the_queue_does_not_merge_the_base_over_an_ignored_file(repo, mine, added):
    wt = _ignoring(repo)
    _land(wt, "src/a.py")
    at, head = _put(wt, mine), _git(wt, "rev-parse", "HEAD")
    _base_adds(repo, added)
    why = _bring_in(repo, wt)
    assert at.is_file() and at.read_text() == MINE
    assert mine in why and "ignore" in why and "conflicts" not in why
    assert _git(wt, "rev-parse", "HEAD") == head and W.merging(wt) is False


def test_an_ignored_file_that_loses_nothing_does_not_stop_the_queue(repo):
    wt = _ignoring(repo)
    _land(wt, "src/a.py")
    _base_adds(repo, "local.txt", MINE)
    _put(wt, "local.txt")
    other = _put(wt, "local-other.txt")
    assert _bring_in(repo, wt) == ""
    assert other.read_text() == MINE and "local.txt" in _git(wt, "ls-files")
