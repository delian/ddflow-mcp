"""Completion reads the index that `Store` builds, and only a schema it knows
(B-IDX-completion-bug-state). Its other tests use small hand-made databases, which is how a state
the real index stores as "" went unnoticed.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from ddflow.infra import store as S
from ddflow.infra.log import EventLog
from ddflow.services import completion_ids as CI


@pytest.fixture
def index(log, repo, cfg, monkeypatch):
    """An index of one bug in each state, built from the log."""
    for bug in ("B-open", "B-fixed", "B-invalid"):
        log.append("bug.found", bug, {"summary": f"what {bug} is"})
    log.append("bug.fixed", "B-fixed", {"regression_test": "tests/test_x.py::test_y"})
    log.append("bug.invalid", "B-invalid", {"reason": "not one"})
    store = S.Store(repo, cfg)
    store.rebuild(log)
    monkeypatch.setattr(
        EventLog, "read_all", lambda *a, **k: pytest.fail("completion read the log")
    )
    return str(store.path)


@pytest.mark.parametrize("state", ["open", "fixed", "invalid"])
def test_each_bug_completes_under_its_own_state(index, state):
    assert CI.complete_ids("B-", "bug", state, index=index) == [f"B-{state}"]


def test_an_index_of_an_unknown_schema_offers_nothing(index):
    assert CI.complete_ids("B-", index=index) and CI.kinds(index=index) and CI.states(index=index)
    with closing(sqlite3.connect(index)) as con, con:
        con.execute("update meta set v = '9999' where k = 'schema'")
    assert CI.complete_ids("B-", index=index) == []
    assert CI.kinds(index=index) == [] and CI.states(index=index) == []


@pytest.mark.parametrize("gone", ["drop table meta", "delete from meta where k = 'schema'"])
def test_an_index_that_does_not_say_its_schema_offers_nothing(index, gone):
    with closing(sqlite3.connect(index)) as con, con:
        con.execute(gone)
    assert CI.complete_ids("B-", index=index) == []


def test_the_schema_this_version_writes_is_a_known_one():
    assert str(S.SCHEMA) in CI.SCHEMAS, (
        "see what the new schema changed in the state columns, then add it to completion_ids.SCHEMAS"
    )
