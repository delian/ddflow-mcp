"""B74e8081825: a lesson that another one replaced says so wherever a search brings it up.

`lesson show` said it; `recall`, `lesson search` and the two briefs printed the old rule beside the new
one as if both held."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli

MARK = "[superseded -> L2]"
OLD, NEW = "heron nests want a tall ladder", "heron nests want a drone"


@pytest.fixture
def two(repo):
    installed_project(repo)
    for args in (
        ("lesson", "add", "--id", "L1", "--title", OLD, "--rule", "climb to it"),
        ("lesson", "add", "--id", "L2", "--title", NEW, "--rule", "fly to it", "--supersedes", "L1", "--new"),
        ("task", "add", "T1", "--title", "count the heron nests", "--globs", "a.py"),
    ):  # fmt: skip
        code, _out, err = run_cli(repo, *args)
        assert code == 0, err
    return repo


@pytest.mark.parametrize(
    "command",
    [
        ("recall", "heron nests"),
        ("lesson", "search", "heron nests"),
        ("brief", "--item", "T1"),
        ("brief", "--item", "T1", "--for-agent", "w1"),
    ],
    ids=["recall", "lesson search", "brief", "launch brief"],
)
def test_a_replaced_lesson_says_what_replaced_it(two, command):
    code, out, err = run_cli(two, *command)
    assert code == 0, err
    [old] = [line for line in out.splitlines() if OLD in line]
    [new] = [line for line in out.splitlines() if NEW in line]
    assert MARK in old, old
    assert "superseded" not in new, new
