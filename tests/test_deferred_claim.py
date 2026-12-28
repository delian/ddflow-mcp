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
    return NS(
        ci=NS(
            full_suite_interval_s=60,
            full_suite_max_wait_s=86400,
            full_suite_backoff_s=0,
            timeout_s=timeout_s,
            suite_queue_grace_s=30,
        )
    )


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
    repo = tmp_path
    (repo / ".ddflow").mkdir()
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    got = DR.start_if_due(repo, _cfg(), now=1e6, idle=True, spawn=lambda c, cwd, log: 4242)
    assert got.startswith("started")
    claim = json.loads((repo / ".ddflow" / "local" / DR.RUN_MARKER).read_text("utf-8"))
    held = claim
    assert held.pop("token"), "the word its own run knows the claim by"
    assert held == {
        "pid": 4242,
        "host": jobs.host(),
        "at": 1e6,
        "start": "",
    }  # 4242: no such process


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


def test_a_claim_from_the_future_or_with_a_non_finite_time_is_not_live():
    me = {"pid": current_pid(), "host": jobs.host()}
    assert DR.claim_live({**me, "at": 1e30}, now=1000.0, deadline_s=3600) is False
    assert DR.claim_live({**me, "at": float("inf")}, now=1000.0, deadline_s=3600) is False
    assert DR.claim_live({**me, "at": float("nan")}, now=1000.0, deadline_s=3600) is False


def test_an_unreadable_claim_is_not_taken_over(tmp_path):
    repo = tmp_path
    (repo / ".ddflow" / "local").mkdir(parents=True)
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    marker.write_text("{ not json", "utf-8")
    assert DR.read_claim(marker) is None
    marker.write_text("[1, 2]", "utf-8")
    assert DR.read_claim(marker) is None  # valid JSON, not a record
    now = marker.stat().st_mtime + 5  # a fresh damaged marker: a claim being written
    DR.store_for(repo).add(D.Request("T1", "a" * 40, now - 5))
    got = DR.start_if_due(
        repo, _cfg(), now=now, idle=True, spawn=lambda *a: pytest.fail("must not start")
    )
    assert got.startswith("not started")
    marker.unlink()
    assert DR.read_claim(marker) == {}  # no marker: nothing is claimed


def test_the_claim_deadline_follows_the_ci_budget_and_never_a_hidden_floor():
    assert DR._deadline_s(_cfg(timeout_s=900)) == 900
    assert DR._deadline_s(_cfg(timeout_s=0)) == 86400  # unlimited budget: the longest request wait


def test_rebuilding_adds_each_item_once_under_one_lock(tmp_path):
    import threading

    store = D.Store(tmp_path / "d.json")
    items = {f"I{n}": _awaiting(f"I{n}", f"{n:040d}") for n in range(5)}
    threads = [
        threading.Thread(target=lambda: DR.rebuild_from_gates(store, items, now=1.0))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.item for r in store.requests()) == sorted(items)  # none twice, none lost


def test_an_integer_too_large_for_a_float_is_not_a_time():
    me = {"pid": current_pid(), "host": jobs.host()}
    assert DR.claim_live({**me, "at": 10**400}, now=1000.0, deadline_s=3600) is False


def test_a_damaged_marker_is_taken_over_once_it_is_older_than_the_deadline(tmp_path):
    import os

    repo = tmp_path
    (repo / ".ddflow" / "local").mkdir(parents=True)
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    marker.write_text("{ not json", "utf-8")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 5))
    now = marker.stat().st_mtime + 10  # fresh: still treated as a claim in progress
    fresh = DR.start_if_due(repo, _cfg(900), now=now, idle=True, spawn=lambda *a: pytest.fail("no"))
    assert fresh.startswith("not started")
    os.utime(marker, (1.0, 1.0))  # old
    got = DR.start_if_due(repo, _cfg(900), now=now, idle=True, spawn=lambda c, cwd, log: 77)
    assert got.startswith("started")


# --- a live run keeps its claim past the deadline; a recycled pid does not -----------------------


def test_a_live_run_with_its_start_identity_keeps_the_claim_past_the_deadline():
    claim = {
        "pid": current_pid(),
        "host": jobs.host(),
        "at": 1000.0,
        "start": jobs.proc_start(current_pid()),
    }
    assert claim["start"], "this platform reports process start times"
    assert DR.claim_live(claim, now=1000.0 + 10 * 3600, deadline_s=3600) is True


def test_a_recycled_pid_has_another_start_identity_and_does_not_hold_the_claim():
    claim = {"pid": current_pid(), "host": jobs.host(), "at": 1000.0, "start": "1"}
    assert (
        DR.claim_live(claim, now=1001.0, deadline_s=3600) is False
    )  # not even inside the deadline


def test_without_a_start_identity_the_deadline_still_bounds_the_claim():
    claim = {"pid": current_pid(), "host": jobs.host(), "at": 1000.0}
    assert DR.claim_live(claim, now=1000.0 + 3601, deadline_s=3600) is False


def test_a_damaged_marker_with_a_future_file_time_is_still_taken_over(tmp_path):
    import os

    repo = tmp_path
    (repo / ".ddflow" / "local").mkdir(parents=True)
    marker = repo / ".ddflow" / "local" / DR.RUN_MARKER
    marker.write_text("{ not json", "utf-8")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 5))
    os.utime(marker, (1e6 + 10**7, 1e6 + 10**7))  # restored from a backup with a time ahead
    got = DR.start_if_due(repo, _cfg(900), now=1e6, idle=True, spawn=lambda c, cwd, log: 78)
    assert got.startswith("started")


def test_start_if_due_records_the_runs_start_identity(tmp_path):
    from ddflow.adapters.proc import current_pid

    repo = tmp_path
    (repo / ".ddflow").mkdir()
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 5))
    DR.start_if_due(repo, _cfg(), now=1e6, idle=True, spawn=lambda c, cwd, log: current_pid())
    claim = json.loads((repo / ".ddflow" / "local" / DR.RUN_MARKER).read_text("utf-8"))
    assert claim["start"] == jobs.proc_start(current_pid())


def test_claim_marker_reads_and_stats_are_driven_by_fsio_fakes(tmp_path, monkeypatch):
    """B-deferred-run-ports: marker and process decisions use adapter-supplied facts."""
    assert hasattr(DR, "fsio"), "claim marker reads and stats bypass the Fsio port"
    assert hasattr(DR, "proc"), "claim liveness and process identity bypass the Proc port"
    marker = tmp_path / "absent-marker"
    monkeypatch.setattr(
        DR.fsio,
        "read_text",
        lambda path, encoding="utf-8": '{"pid": 41, "host": "fake", "at": 1.0}',
    )
    monkeypatch.setattr(DR.fsio, "stat_mtime", lambda path: 100.0)
    monkeypatch.setattr(DR.proc, "alive", lambda pid: pid == 42)
    monkeypatch.setattr(DR.proc, "proc_start", lambda pid: "start-42")

    assert DR.read_claim(marker) == {"pid": 41, "host": "fake", "at": 1.0}
    assert DR._stale_marker(marker, now=101.0, deadline_s=1.0) is True
    claim = {"pid": 42, "host": jobs.host(), "at": 1000.0, "start": "start-42"}
    assert DR.claim_live(claim, now=999999.0, deadline_s=1.0) is True
    assert DR.claim_live({**claim, "pid": 41}, now=1001.0, deadline_s=10.0) is False
    assert DR.claim_live({**claim, "start": "old-process"}, now=1001.0, deadline_s=10.0) is False

    repo = tmp_path / "repo"
    removed = []
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 5))
    monkeypatch.setattr(DR.fsio, "unlink", lambda path, missing_ok: removed.append(path))

    def refuse(command, cwd, log):
        raise OSError("spawn refused")

    with pytest.raises(OSError, match="spawn refused"):
        DR.start_if_due(repo, _cfg(), now=1e6, idle=True, spawn=refuse)
    assert removed == [repo / ".ddflow" / "local" / DR.RUN_MARKER]


@pytest.mark.parametrize("stat_result", [None, ("", [])])
def test_alive_detects_disappearance_between_stat_and_pid_probe(monkeypatch, stat_result):
    """R6bd8dc9e7b: a process that vanishes before its /proc read is not alive."""
    from ddflow.adapters import proc

    running = True

    def disappeared(pid):
        nonlocal running
        running = False  # the process vanished before its /proc record could be read
        return stat_result

    monkeypatch.setattr(proc, "_process_stat_parts", disappeared)
    monkeypatch.setattr(proc, "pid_exists", lambda pid: running)

    assert proc.alive(42) is False


def test_damaged_parent_pid_does_not_erase_process_start_identity(monkeypatch):
    """B-deferred-run-ports: a valid start field survives damage elsewhere in the stat record."""
    from ddflow.adapters import proc

    fields = ["S", "not-a-pid"] + ["0"] * 18
    fields[19] = "start-ticks"
    monkeypatch.setattr(proc, "_process_stat_parts", lambda pid: ("runner", fields))
    claim = {"pid": 42, "host": jobs.host(), "at": 1000.0, "start": "start-ticks"}

    assert proc.proc_start(42) == "start-ticks"
    assert DR.claim_live(claim, now=1001.0, deadline_s=10.0) is True


def test_zero_pid_does_not_keep_a_local_claim_live(monkeypatch):
    """B-deferred-run-ports: pid zero names a process group, never a live deferred runner."""
    monkeypatch.setattr(DR.proc, "_process_stat_parts", lambda pid: None)
    monkeypatch.setattr(DR.proc, "pid_exists", lambda pid: True)
    claim = {"pid": 0, "host": jobs.host(), "at": 1000.0}

    assert DR.claim_live(claim, now=1001.0, deadline_s=10.0) is False
