"""Per-verb latency budget (bug B3c0bc94fc3): a read command folds the log ONCE.

`ddflow similar`, `show`, `bug found`, `claim` took tens of seconds to minutes on a 300k-event
log. The profile (docs in the fix commit) put the time in read + fold, and `similar` folded
the log twice in one process: `_load` for the state, then `Store.ensure` for the index. Wall
clock is useless as a gate on a shared host (load 75), so the budget is counted in the
expensive operations a verb may perform: folds of the whole log and uncached log parses.

The seed of `Store` (`ddflow.infra.store.seed_fold`) is a derived, in-process cache keyed on
the identity of the events a state was folded from: any change to the log hands `ensure` a
different event list, so it folds again. Those cases are pinned here too.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ddflow.api._base import _load_fresh
from ddflow.api.knowledge import retrieval
from ddflow.infra import store as store_mod
from ddflow.infra.log import EventLog, read_memo
from ddflow.infra.store import Store

#: Folds of the whole log one `similar` may do. One: the state it answers from.
FOLDS_PER_SIMILAR = 1
#: Generous wall budget for the small fixture, so a pathological regression still fails on a
#: loaded host without being a timing test of the host.
WALL_BUDGET_S = 60.0


@pytest.fixture
def populated(repo):
    log = EventLog(repo, "agent-test")
    for i in range(40):
        log.append(
            "lesson.recorded", f"L{i}", {"title": f"Rule number {i}", "rule": f"do thing {i}"}
        )
    log.append("phase.added", "P1", {"title": "phase one"})
    return repo, log


@pytest.fixture
def folds(monkeypatch):
    """Every fold of a whole log, by whoever made it: the names `fold` is bound to."""
    calls: list[int] = []
    real = store_mod._projection.fold

    def counting(events, **kw):
        calls.append(len(events))
        return real(events, **kw)

    monkeypatch.setattr("ddflow.api._base.fold", counting)
    monkeypatch.setattr(store_mod._projection, "fold", counting)
    return calls


def test_similar_folds_the_log_once(populated, folds):
    repo, _ = populated
    t = time.monotonic()
    with read_memo():
        out = retrieval.similar(repo, "Rule number 7 about things")
    assert out.ok, out
    assert len(folds) <= FOLDS_PER_SIMILAR, f"folded {len(folds)} times: {folds}"
    assert time.monotonic() - t < WALL_BUDGET_S


def test_a_second_similar_after_the_index_is_current_folds_once_more_at_most(populated, folds):
    repo, _ = populated
    with read_memo():
        retrieval.similar(repo, "Rule number 7")
    folds.clear()
    with read_memo():
        retrieval.similar(repo, "Rule number 9")
    assert len(folds) <= FOLDS_PER_SIMILAR, folds


def test_an_append_after_the_load_is_never_missed_by_the_index(populated, folds):
    """Invalidation: the seed names the events it was folded from. A log that grew since
    holds other objects, so the index folds the newer log and projects the new record."""
    repo, log = populated
    cfg_log, cfg, st = _load_fresh(repo)
    from ddflow.infra.store import seed_fold

    seed_fold(st, cfg_log.read_all())
    log.append(
        "lesson.recorded", "Lnew", {"title": "Zebra crossing rule", "rule": "look both ways"}
    )
    folds.clear()
    s = Store(repo, cfg)
    state = s.ensure(cfg_log)
    assert "Lnew" in state.lessons
    assert folds, "the grown log was not folded again: a stale seed was used"
    assert "Lnew" in {r["id"] for r in s.connect().execute("select id from lessons")}


def test_a_seed_is_not_used_for_other_events(populated, folds):
    repo, _ = populated
    cfg_log, cfg, st = _load_fresh(repo)
    store_mod.seed_fold(st, cfg_log.read_all()[:-1])  # folded from fewer events than the log holds
    folds.clear()
    Store(repo, cfg).ensure(cfg_log)
    assert folds


def test_a_seed_dies_with_its_state(populated):
    repo, _ = populated
    log, _cfg, st = _load_fresh(repo)
    events = log.read_all()
    store_mod.seed_fold(st, events)
    assert store_mod.seeded_fold(events) is st
    del st
    import gc

    gc.collect()
    assert store_mod.seeded_fold(events) is None


def test_the_seed_is_bounded(populated):
    repo, _ = populated
    log, _cfg, _st = _load_fresh(repo)
    held = []
    for _ in range(store_mod.SEED_MAX + 5):
        _l, _c, s = _load_fresh(repo)
        held.append(s)
        store_mod.seed_fold(s, log.read_all())
    assert store_mod.seed_count() <= store_mod.SEED_MAX


def test_dropping_the_index_still_gives_the_same_rows(populated):
    """Derived and rebuildable: with or without a seed the index holds the same rows."""
    repo, _ = populated
    log, cfg, st = _load_fresh(repo)
    store_mod.seed_fold(st, log.read_all())
    a = Store(repo, cfg)
    a.ensure(log)
    rows = sorted(tuple(r) for r in a.connect().execute("select id, title from lessons"))
    a.path.unlink()
    store_mod.clear_seeds()
    b = Store(repo, cfg)
    b.ensure(log)
    assert rows == sorted(tuple(r) for r in b.connect().execute("select id, title from lessons"))
