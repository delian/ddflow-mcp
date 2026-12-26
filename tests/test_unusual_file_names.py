"""A file whose name git quotes in a plain listing (accents, quotes, brackets) is the same file to a
deferred run and to the sha check (B6087874240)."""

from __future__ import annotations

import pytest
from test_verify_shas import _commit

from ddflow.services import deferred as D
from ddflow.services import verify_shas as VS

NAMES = ["tests/test_café.py", 'tests/test "a".py', "tests/test_[x].py"]


@pytest.mark.parametrize("name", NAMES)
def test_the_merge_that_changed_the_failing_file_is_named(repo, name):
    _commit(repo, "seed.txt", "s\n", "seed")
    mine = _commit(repo, name, "x = 1\n", "T1")
    other = _commit(repo, "other.py", "o = 1\n", "T2")
    asked = [D.Request("T1", mine, 1.0), D.Request("T2", other, 2.0)]
    assert D.touched_by(repo, other, asked, {name}) == {"T1"}


@pytest.mark.parametrize("name", NAMES)
def test_a_lost_landing_is_found_again_by_its_paths(repo, name):
    _commit(repo, "seed.txt", "s\n", "seed")
    if "[" in name:  # as a pattern the name means this file, which the landing never touched
        _commit(repo, "tests/test_x.py", "p = 1\n", "T1: another file")
    landed = _commit(repo, name, "x = 1\n", "T1: the landing")
    _commit(repo, "other.py", "o = 1\n", "later")
    row = VS.check_item(repo, {"sha": "1" * 40, "done": {"files": [name]}}, item="T1")
    assert (row.status, row.equivalent) == (VS.REWRITTEN, landed), row.line()


def test_changes_git_cannot_list_count_as_touching(repo, monkeypatch):
    _commit(repo, "seed.txt", "s\n", "seed")
    sha = _commit(repo, "a.py", "a = 1\n", "T1")
    monkeypatch.setattr(D.W, "git_paths", lambda *_a, **_k: None)
    assert D.touched_by(repo, sha, [D.Request("T1", sha, 1.0)], {"b.py"}) == {"T1"}
