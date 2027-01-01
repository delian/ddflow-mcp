"""Bde8eb3bc05: what a merge wrote is known by its content, whatever git thinks of its timestamp.

With `diff.autoRefreshIndex` off, `git diff --quiet` calls a file changed as soon as its timestamps
are. Eight merge tests failed so in a whole-suite run, all in one worker: the guard of unreviewed
code had switched the setting off in that process. A person who has it off met the same: a file
that an interrupted put-back had set aside was never put back."""

from __future__ import annotations

import os

import pytest
from test_merge_faults import capture, taken_up
from test_merge_leaves_nothing import dirty_repo, killed, merge
from test_merge_two_at_once import run

from ddflow.infra.worktree import _mergeroll as RB


@pytest.fixture(autouse=True)
def no_refresh(monkeypatch):
    n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", "diff.autoRefreshIndex")
    monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", "false")
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(n + 1))


@pytest.fixture
def left(tmp_path):
    """A merge killed with its files staged and on disk."""
    repo = dirty_repo(tmp_path)
    killed(repo)
    return repo


def test_a_file_set_aside_and_returned_is_put_back(left):
    (left / "code.py").unlink()
    scratch = capture(left, "code.py", "changed by the item\n", RB._CAPTURE_FORMAT)
    taken_up(left)
    assert not scratch.exists()


def test_a_file_whose_timestamp_alone_changed_is_put_back(left):
    os.utime(left / "code.py", (1, 1))  # an old one: git looks into a file newer than its index
    assert merge(left, "b").ok


@pytest.mark.parametrize("what", ["content", "mode", "a link in its place", "gone"])
def test_what_somebody_really_changed_is_still_left_to_them(left, what):
    path = left / "code.py"
    if what == "content":
        path.write_text("somebody's edit\n")
    elif what == "mode":
        path.chmod(0o755)
    else:
        path.unlink()
        if what != "gone":
            path.symlink_to("notes.md")
    r = merge(left, "b")
    assert not r.ok and not r.attempted and "code.py" in r.err
    assert run(left, "diff", "--cached", "--name-only"), "what is staged was not touched"
