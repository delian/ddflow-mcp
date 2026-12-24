"""The index is a function of the log only (bug B-IDX-lease-seed).

`_load` re-times leases for the command that runs (`services.leaseclock.localize`: another
clone's from when this clone first saw it, this clone's from its unwritten heartbeats) and
shares its fold with the index. The re-timed values must stay in the command: the same log
gives the same rows whichever command built the index, in whichever clone, at whatever time.
"""

from __future__ import annotations

import time

import pytest

from ddflow.api._base import _load_fresh, events_of
from ddflow.infra import store as store_mod
from ddflow.infra.log import EventLog, read_memo
from ddflow.infra.store import Store
from ddflow.services import leaseclock

TTL = 3600
#: How long ago the lease was claimed, by the log.
AGO = 1000.0


def _rows(store: Store) -> list[tuple]:
    con = store.connect()
    try:
        return sorted(tuple(r) for r in con.execute("select * from items"))
    finally:
        con.close()


def _expires(store: Store, item: str = "T1") -> float:
    con = store.connect()
    try:
        return con.execute("select lease_expires from items where id = ?", (item,)).fetchone()[0]
    finally:
        con.close()


@pytest.fixture(params=["another clone's lease", "a heartbeat kept only locally"])
def leased(repo, request):
    """A project whose one live lease a load re-times, and when the log says it was renewed."""
    log = EventLog(repo, "agent-test")
    mine = log.clone_id()
    at = round(time.time() - AGO, 3)
    foreign = request.param.startswith("another")
    log.append("task.added", "T1", {"title": "one"})
    log.append("task.added", "T2", {"title": "never leased"})
    ev = log.append(
        "lease.acquired",
        "T1",
        {"holder": "h", "at": at, "ttl_s": TTL, "clone": "ffffffff" if foreign else mine},
    )
    if not foreign:
        assert leaseclock.note_live(log, ev.id, at + AGO / 2)
    store_mod.clear_seeds()
    return repo, at


@pytest.fixture
def folds(monkeypatch):
    calls: list[int] = []
    real = store_mod._projection.fold

    def counting(events, **kw):
        calls.append(len(events))
        return real(events, **kw)

    monkeypatch.setattr("ddflow.api._base.fold", counting)
    monkeypatch.setattr(store_mod._projection, "fold", counting)
    return calls


def _clean_rows(repo, cfg) -> list[tuple]:
    """The rows a process that loaded nothing derives from the same log."""
    store_mod.clear_seeds()
    clean = Store(repo, cfg)
    clean.rebuild(EventLog(repo, "agent-test"))
    return _rows(clean)


def test_a_load_then_ensure_stores_what_a_clean_rebuild_stores(leased, folds):
    repo, at = leased
    with read_memo():
        log, cfg, st = _load_fresh(repo)
        assert st.items["T1"].lease.renewed_at > at + 1, "the load re-timed nothing: no test"
        store = Store(repo, cfg)
        store.ensure(log)
    assert len(folds) == 1, "the ordinary path shares the loader's one fold"
    assert _expires(store) == at + TTL
    assert _rows(store) == _clean_rows(repo, cfg)


def test_a_state_handed_to_ensure_is_stored_as_the_log_has_it(leased, folds):
    """`brief` passes its own State as ``folded`` instead of relying on the seed."""
    repo, at = leased
    with read_memo():
        log, cfg, st = _load_fresh(repo)
        store = Store(repo, cfg)
        store.ensure(log, folded=st, folded_from=events_of(st))
    assert len(folds) == 1
    assert _expires(store) == at + TTL
    assert _rows(store) == _clean_rows(repo, cfg)


def test_an_incremental_refresh_stores_the_recorded_lease_too(leased):
    repo, at = leased
    log = EventLog(repo, "agent-test")
    _log, cfg, _st = _load_fresh(repo)
    store = Store(repo, cfg)
    store.rebuild(log)
    log.append("task.added", "T3", {"title": "appended"})
    with read_memo():
        log2, _cfg, st = _load_fresh(repo)
        store.ensure(log2)
    assert "T3" in st.items
    assert _expires(store) == at + TTL
    assert _rows(store) == _clean_rows(repo, cfg)


def test_the_command_keeps_its_own_lease_times(leased):
    """Projecting the recorded times must not take the re-timed ones from the command."""
    repo, _at = leased
    with read_memo():
        log, cfg, st = _load_fresh(repo)
        before = st.items["T1"].lease.renewed_at
        Store(repo, cfg).ensure(log)
    assert st.items["T1"].lease.renewed_at == before


def test_a_state_of_unknown_origin_is_not_stored(leased, folds):
    """No record of what the log said about its leases: fold again rather than trust it."""
    repo, at = leased
    with read_memo():
        log, cfg, st = _load_fresh(repo)
        events = events_of(st)
        store_mod.clear_seeds()
        folds.clear()
        store = Store(repo, cfg)
        store.ensure(log, folded=st, folded_from=events)
    assert len(folds) == 1
    assert _expires(store) == at + TTL


def test_seeding_again_after_the_leases_moved_keeps_the_recorded_times(leased):
    repo, at = leased
    with read_memo():
        log, cfg, st = _load_fresh(repo)
        store_mod.seed_fold(st, log.read_all())
        store = Store(repo, cfg)
        store.ensure(log)
    assert _expires(store) == at + TTL
