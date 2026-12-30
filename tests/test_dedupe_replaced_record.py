"""Bb7d6de5913: a record that says which one it replaces is not refused as a copy of that one.

`lesson add --supersedes L1` and `decision add --supersedes D1` were asked whether they duplicate the
very record they name. Any other record they read like still asks."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli

REFUSED = 3
OLD = "heron nests on the north shore want a tall ladder and two climbers"
NEW = "heron nests on the north shore want a tall ladder and three climbers"
BODY = {"lesson": "--rule", "decision": "--decision"}


def _add(repo, kind, rid, title, *more, body="take the ladder from the boat shed"):
    return run_cli(repo, kind, "add", "--id", rid, "--title", title, BODY[kind], body, *more)


@pytest.fixture(params=["lesson", "decision"])
def kind(repo, request, monkeypatch):
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "ask")  # conftest turns the check off
    installed_project(repo)
    code, _out, err = _add(repo, request.param, "R1", OLD)
    assert code == 0, err
    return request.param


def test_the_record_it_replaces_is_no_duplicate(repo, kind):
    assert _add(repo, kind, "R2", NEW)[0] == REFUSED, "they must read alike, or this proves nothing"
    code, _out, err = _add(repo, kind, "R2", NEW, "--supersedes", "R1")
    assert code == 0, err
    _code, out, _err = run_cli(repo, kind, "show", "R1")
    assert "superseded" in out and "R2" in out, out


def test_the_dry_run_says_the_same(repo, kind):
    code, out, _err = _add(repo, kind, "R2", NEW, "--supersedes", "R1", "--check")
    assert code == 2 and "R1" not in out, out


def test_another_record_it_reads_like_still_asks(repo, kind):
    assert _add(repo, kind, "R2", OLD.replace("two", "four"), "--new")[0] == 0
    code, out, err = _add(repo, kind, "R3", NEW, "--supersedes", "R1")
    assert code == REFUSED and "R2" in out + err, out + err


def test_an_exact_copy_is_still_named(repo, kind):
    """The same words are no new version."""
    code, out, _err = _add(repo, kind, "R2", OLD, "--supersedes", "R1", "--check")
    assert code == 0 and "R1" in out, out
