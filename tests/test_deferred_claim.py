"""The deferred run's claim names its host and a deadline, and the requests are rebuilt from the
awaiting gates (B-deferred-run-known-limits)."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from ddflow.adapters.proc import current_pid
from ddflow.core.model import GateRecord, Item
from ddflow.services import deferred as D
from ddflow.services import jobs
from ddflow.services.ci import deferred_run as DR


def _cfg(timeout_s=3600):
    return NS(ci=NS(full_suite_interval_s=60, full_suite_max_wait_s=86400, timeout_s=timeout_s))


def test_a_claim_of_a_live_pid_on_this_host_inside_its_deadline_holds():
    claim = {"pid": current_pid(), "host": jobs.host(), "at": 1000.0}
    assert DR.claim_live(claim, now=1500.0, deadline_s=3600) is True


def test_a_recycled_pid_past_the_deadline_no_longer_blocks_the_run():
    claim = {"pid": current_pid(), "host": jobs.host(), "at": 1000.0}  # alive, but long ago
    assert DR.claim_live(claim, now=1000.0 + 3601, deadline_s=3600) is False


def test_a_claim_of_a_dead_pid_is_not_live():
    claim = {"pid": 2**22 + 12345, "host": jobs.host(), "at": 1000.0}
    assert DR.claim_live(claim, now=1001.0, deadline_s=3600) is False


def test_a_claim_of_another_host_cannot_be_checked_so_only_its_deadline_decides():
    claim = {"pid": current_pid(), "host": "elsewhere", "at": 1000.0}
    assert DR.claim_live(claim, now=1500.0, deadline_s=3600) is True  # the pid means nothing here
    assert DR.claim_live(claim, now=1000.0 + 3601, deadline_s=3600) is False


def test_a_claim_without_a_time_is_not_trusted():
    assert (
        DR.claim_live({"pid": current_pid(), "host": jobs.host()}, now=1.0, deadline_s=3600)
        is False
    )
    assert DR.claim_live({}, now=1.0, deadline_s=3600) is False


def test_start_if_due_writes_host_time_and_the_run_pid(tmp_path):
    from ddflow.config import Config

    repo = tmp_path
    (repo / ".ddflow").mkdir()
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    got = DR.start_if_due(repo, _cfg(), now=1e6, idle=True, spawn=lambda c, cwd, log: 4242)
    assert got.startswith("started")
    claim = json.loads((repo / ".ddflow" / "local" / DR.RUN_MARKER).read_text("utf-8"))
    assert claim == {"pid": 4242, "host": jobs.host(), "at": 1e6}
    del Config


def test_a_stale_claim_is_replaced_not_obeyed(tmp_path):
    repo = tmp_path
    (repo / ".ddflow" / "local").mkdir(parents=True)
    old = {"pid": current_pid(), "host": jobs.host(), "at": 1.0}
    (repo / ".ddflow" / "local" / DR.RUN_MARKER).write_text(json.dumps(old), "utf-8")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 5))
    got = DR.start_if_due(repo, _cfg(), now=1e6, idle=True, spawn=lambda c, cwd, log: 4243)
    assert got.startswith("started")


# --- rebuilding the requests ---------------------------------------------------------------------


def _awaiting(item_id, sha, deferred=True):
    it = Item(id=item_id, kind="task", title="t")
    it.merged_sha = sha
    it.gates["ci"] = GateRecord(
        gate="ci", outcome="partial", evidence={"ci_scope": {"deferred": deferred}}
    )
    return it


def test_requests_are_rebuilt_for_merged_items_whose_ci_awaits(tmp_path):
    store = D.Store(tmp_path / "d.json")
    items = {
        "A": _awaiting("A", "1" * 40),
        "B": _awaiting("B", "2" * 40, deferred=False),  # an ordinary partial: not ours
        "C": _awaiting("C", ""),  # not merged yet: no commit to cover
    }
    assert DR.rebuild_from_gates(store, items, now=5.0) == 1
    assert [(r.item, r.sha) for r in store.requests()] == [("A", "1" * 40)]
    assert DR.rebuild_from_gates(store, items, now=6.0) == 0  # once only


def test_a_lost_store_is_rebuilt_and_a_settled_item_is_not(tmp_path):
    path = tmp_path / "d.json"
    store = D.Store(path)
    items = {"A": _awaiting("A", "1" * 40)}
    DR.rebuild_from_gates(store, items, now=5.0)
    path.unlink()  # the store is lost
    assert DR.rebuild_from_gates(D.Store(path), items, now=9.0) == 1
    items["A"].gates["ci"] = GateRecord(gate="ci", outcome="passed")
    path.unlink()
    assert DR.rebuild_from_gates(D.Store(path), items, now=10.0) == 0


@pytest.mark.parametrize("interval", [0])
def test_nothing_is_rebuilt_when_the_deferral_is_off(tmp_path, interval):
    store = D.Store(tmp_path / "d.json")
    cfg = NS(ci=NS(full_suite_interval_s=interval))
    assert DR.rebuild_if_on(cfg, store, {"A": _awaiting("A", "1" * 40)}, now=1.0) == 0
