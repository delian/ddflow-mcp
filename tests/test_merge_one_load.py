"""Merge and complete read and fold the event log once (PP-one-load-merge-complete), still decide from
every event there is, and report the item as it was when they judged it."""

from __future__ import annotations

import importlib
import json

import pytest
from _cli_helpers import run_cli_here
from conftest import run_cli
from test_stop_protocol import AGENT, OTHER, _as, _item, _kinds
from test_stop_protocol_stop import _ready_to_land
from test_write_single_load import Cost

from ddflow.api import lifecycle, refusal_ask
from ddflow.core.model import fold
from ddflow.services import ledger

M = importlib.import_module("ddflow.api.lifecycle.merge")


def _here(repo, *argv):
    code, out, err = run_cli_here(repo, "--json", *argv, agent=AGENT)
    return code, (json.loads(out) if out.strip() else {}), out + err


@pytest.fixture
def ready(repo):
    return _ready_to_land(repo)


def test_merge_reads_and_folds_the_log_once(repo, ready, monkeypatch):
    cost = Cost(repo, monkeypatch)
    code, data, text = _here(repo, "merge", "T1")
    assert code == 0, text
    assert data["worktree_removed"] and not ready.exists()
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    assert _item(repo).merged_sha and _item(repo).lease is None


def test_complete_reads_and_folds_the_log_once(repo, ready, monkeypatch):
    assert run_cli(repo, "merge", "T1", agent=AGENT)[0] == 0
    monkeypatch.setattr(refusal_ask, "ask", lambda *_a: "")  # after the command: a load of its own
    cost = Cost(repo, monkeypatch)
    monkeypatch.setattr(ledger, "fold", fold)  # of the item's own events, not of the log
    code, _data, text = _here(repo, "complete", "T1", "--model", "claude-opus-4")
    assert code == 0, text
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)


def test_a_lease_another_lane_got_since_the_load_refuses_the_merge(repo, ready, monkeypatch):
    """What `merge` loaded says the lease is its own; the log says otherwise by the time it asks."""
    real, done = M._require, []

    def first(*args, **kw):
        found = real(*args, **kw)
        if not done:
            assert _as(repo, AGENT, "release", "T1")[0] == 0
            done.append(_as(repo, OTHER, "claim", "T1", "--no-worktree")[0])
        return found

    monkeypatch.setattr(M, "_require", first)
    code, _data, text = _here(repo, "merge", "T1")
    assert done == [0] and code == 3 and OTHER in text, text
    it = _item(repo)
    assert not it.merged_sha and it.lease.holder == OTHER and ready.is_dir()


def test_what_another_lane_writes_meanwhile_is_followed_not_read_again(repo, ready, monkeypatch):
    cost = Cost(repo, monkeypatch, other=True)
    code, _data, text = _here(repo, "merge", "T1")
    assert code == 0 and cost.wrote, text
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    assert _item(repo).merged_sha and _item(repo, "THEIRS").title == "theirs"


def test_merge_reports_the_item_as_it_was_judged(repo, ready, monkeypatch):
    """The end of the lease and the merge gate are written while `merge` still holds the item."""
    real, seen = M._dispose_tree, []

    def last(repo_, cfg, log, it, *args, **kw):
        seen.append((it.lease.holder, it.merged_sha, "merge" in it.gates))
        return real(repo_, cfg, log, it, *args, **kw)

    monkeypatch.setattr(M, "_dispose_tree", last)
    code, _data, text = _here(repo, "merge", "T1")
    assert code == 0, text
    assert seen == [(AGENT, "", False)]


def test_an_item_completed_since_the_load_is_not_completed_twice(repo, ready, monkeypatch):
    assert run_cli(repo, "merge", "T1", agent=AGENT)[0] == 0
    F = importlib.import_module("ddflow.api.lifecycle.complete.finish")
    real, done = F._waiters, []

    def meanwhile(*args):
        if not done:
            done.append(_as(repo, AGENT, "complete", "T1", "--model", "claude-opus-4")[0])
        return real(*args)

    monkeypatch.setattr(F, "_waiters", meanwhile)
    code, _data, text = _here(repo, "complete", "T1", "--model", "claude-opus-4")
    assert done == [0] and code == 2 and "already completed" in text, text
    assert _kinds(repo).count("item.completed") == 1


def test_a_caller_that_is_no_command_has_one_load_too(repo, ready, monkeypatch):
    """The merge queue and the MCP server call the functions themselves."""
    cost = Cost(repo, monkeypatch)
    out = lifecycle.merge(repo, "T1", agent=AGENT)
    assert out.exit == 0, out.reason
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    monkeypatch.setattr(ledger, "fold", fold)  # of the item's own events, not of the log
    out = lifecycle.complete(repo, "T1", agent=AGENT, model="claude-opus-4")
    assert out.exit == 0, out.reason
    assert (cost.reads, cost.folds, cost.locked) == (2, 2, 0)
