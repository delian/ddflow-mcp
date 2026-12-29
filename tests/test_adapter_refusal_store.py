"""The `RefusalStore` port, its local-file adapter and its fake: one contract."""

from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ddflow.adapters import refusal_store as RS
from ddflow.adapters.fakes.refusal_store import FakeRefusalStore
from ddflow.adapters.refusal_store import LocalRefusals, Refusal, RefusalStore


def _row(n: int) -> Refusal:
    return Refusal(f"2999-01-01T00:00:{n:02d}Z", "a", f"ddflow x{n}", "no", RS.FAILED)


def refusal_store_conformance(store: RefusalStore) -> None:
    assert isinstance(store, RefusalStore)
    assert store.read() is None, "nothing was ever kept: not the same as no rows"
    store.begin()
    first = store.read()
    assert first is not None and list(first.rows) == [] and first.since
    store.add(_row(1))
    store.begin()  # again: nothing changes
    store.add(_row(2))
    kept = store.read()
    assert list(kept.rows) == [_row(1), _row(2)] and kept.since == first.since


def _real(_monkeypatch):
    return LocalRefusals(Path(tempfile.mkdtemp()))


def _fake(_monkeypatch):
    return FakeRefusalStore()


CONFORMANCE = {
    "RefusalStore": {"real": _real, "fake": _fake, "cases": refusal_store_conformance}
}  # run by tests/test_ports_contract.py


@pytest.mark.parametrize("kind", ["real", "fake"])
def test_the_first_row_says_from_when_refusals_are_kept(tmp_path, kind):
    store = LocalRefusals(tmp_path) if kind == "real" else FakeRefusalStore()
    store.add(_row(5))
    assert store.read().since == _row(5).at


def test_a_torn_line_of_a_killed_writer_costs_itself_only_and_is_counted(tmp_path):
    store = LocalRefusals(tmp_path)
    store.add(_row(1))
    with store.path.open("a", encoding="utf-8") as f:
        f.write('{"at": "2999-01')  # killed in the middle: no end of line either
    store.add(_row(2))
    kept = store.read()
    assert list(kept.rows) == [_row(1), _row(2)] and (kept.dropped, kept.unread) == (0, 1)


def test_a_file_that_a_killed_writer_left_empty_says_nothing_until_it_is_begun(tmp_path):
    store = LocalRefusals(tmp_path)
    store.path.parent.mkdir(parents=True)
    store.path.touch()
    assert store.read() is None
    store.begin()
    assert store.read().since and list(store.read().rows) == []


def test_writers_at_the_same_time_lose_nothing(tmp_path, monkeypatch):
    """The command line, the server and the edit guard write from different processes."""
    monkeypatch.setattr(RS, "LOCK_WAIT_S", 60.0)  # a busy host must not make one give up
    store = LocalRefusals(tmp_path)
    with ThreadPoolExecutor(8) as pool:
        for i in range(60):
            pool.submit(lambda n=i: store.add(_row(n)))
    kept = store.read()
    assert len(kept.rows) == 60 and kept.unread == 0


def test_a_place_that_cannot_be_written_raises_nothing(tmp_path):
    store = LocalRefusals(tmp_path)
    store.path.mkdir(parents=True)
    store.begin()
    store.add(_row(1))
    assert store.read() is None


def test_the_file_is_bounded_and_says_from_when_it_is_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(RS, "CAP_BYTES", 2000)
    store = LocalRefusals(tmp_path)
    for i in range(60):
        store.add(_row(i))
    kept = store.read()
    assert store.path.stat().st_size <= 2200
    assert kept.rows[-1] == _row(59) and kept.since == kept.rows[0].at
    assert kept.dropped == 60 - len(kept.rows) > 0, "what was cut is counted, over every cut"
