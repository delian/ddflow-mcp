"""A reader sees the old index or the new one, never a damaged one, and reading writes nothing
(B-IDX-publish-race).

The swap removed the live index's `-wal` and `-shm` and then renamed the new file into place, while
every reader opened the index for writing and put those files back.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
from contextlib import closing
from pathlib import Path

import pytest

from ddflow.infra import store as S
from ddflow.infra.store import _projection, _search

ROOT = Path(__file__).resolve().parents[1]


def _fill(log, start: int, n: int) -> None:
    for i in range(start, start + n):
        log.append("task.added", f"T{i}", {"title": f"task {i} " + "words " * 40})


def _whole(con) -> int:
    """The index's items, when every page of it is right."""
    assert [r[0] for r in con.execute("pragma integrity_check")] == ["ok"]
    return con.execute("select count(*) from items").fetchone()[0]


@pytest.fixture
def store(log, repo, cfg):
    _fill(log, 0, 200)
    found = S.Store(repo, cfg)
    found.rebuild(log)
    return found


def _beside(store) -> list[str]:
    """What lies beside the index, the lock of a rebuild aside."""
    return sorted(
        p.name
        for p in store.path.parent.glob("index.db*")
        if p != store.path and not p.name.endswith("-lock")
    )


@pytest.mark.parametrize("incremental", ["1", "0"])
def test_a_reader_that_opens_during_the_swap_and_the_next_one_see_a_whole_index(
    store, log, monkeypatch, incremental
):
    monkeypatch.setenv("DDFLOW_STORE_INCREMENTAL", incremental)
    real, during = _projection.replace_path, []

    def swap(src, dst):
        con = store.connect()
        during.append((con, con.execute("select count(*) from items").fetchone()[0]))
        return real(src, dst)

    monkeypatch.setattr(_projection, "replace_path", swap)
    _fill(log, 200, 100)
    store.rebuild(log)
    assert during, "the swap was seen"
    try:
        with closing(store.connect()) as after:
            assert _whole(after) == 300
        for con, seen in during:
            assert seen == 200 and _whole(con) == 200, "the old index, whole"
    finally:
        for con, _seen in during:
            con.close()


@pytest.mark.parametrize("incremental", ["1", "0"])
def test_a_search_in_progress_during_the_swap_leaves_the_new_index_whole(
    store, log, monkeypatch, incremental
):
    """A search wrote to the index it read. One that was not finished when the new file came had
    its write in a `-wal` that then belonged to the new file: "malformed", for every reader."""
    if not store.fts:
        pytest.skip("the search is held at its full-text query, which this SQLite has not")
    monkeypatch.setenv("DDFLOW_STORE_INCREMENTAL", incremental)
    reading, swapped = threading.Event(), threading.Event()
    real_query, real_replace, found = _search._fts_query, _projection.replace_path, []

    def paused(text):  # inside the search, its connection open
        reading.set()
        assert swapped.wait(30)
        return real_query(text)

    def swap(src, dst):
        monkeypatch.setattr(_search, "_fts_query", paused)
        search = threading.Thread(target=lambda: found.append(store.search("items", "task words")))
        search.start()
        assert reading.wait(30)
        real_replace(src, dst)
        monkeypatch.setattr(_search, "_fts_query", real_query)
        with closing(store.connect()) as con:  # while the search is still going on
            assert _whole(con) == 300
        swapped.set()
        search.join(30)

    monkeypatch.setattr(_projection, "replace_path", swap)
    _fill(log, 200, 100)
    try:
        store.rebuild(log)
    finally:
        swapped.set()
    assert found and found[0], "the search got its answer, from the old index"
    with closing(store.connect()) as con:
        assert _whole(con) == 300


def test_reading_writes_nothing_beside_the_index_or_in_it(store, log):
    before = store.path.read_bytes(), _beside(store)
    with closing(store.connect()) as con:
        assert _whole(con) == 200
        assert _beside(store) == [], "not while it is open either"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("delete from items")
    store.search("items", "task words")
    assert not store.stale(log)
    assert (store.path.read_bytes(), _beside(store)) == before == (before[0], [])


def test_the_index_is_read_in_a_folder_that_cannot_be_written(store, log):
    folder = store.path.parent
    if os.geteuid() == 0:
        pytest.skip("root may write anywhere")
    folder.chmod(0o500)
    try:
        with closing(store.connect()) as con:
            assert _whole(con) == 200
        assert store.search("items", "task words")
    finally:
        folder.chmod(0o700)


def test_several_readers_beside_one_publisher_never_see_damage(store, log, repo):
    """Real processes: readers open, count and check in a loop while the index is swapped, for
    6 seconds and until each has seen three indexes: a busy host made one in that time (B8211b3ee10)."""
    code = textwrap.dedent(
        f"""
        import sys, time
        from contextlib import closing
        from pathlib import Path
        sys.path.insert(0, {str(ROOT)!r})
        from ddflow.infra import store as S
        s, seen, start = S.Store(Path({str(repo)!r})), set(), time.time()
        while len(seen) < 3 or time.time() < start + 6:
            if time.time() > start + 150:  # and one more rebuild: before the limit of a test, 420 s
                sys.exit(f"three indexes in 150 s: saw {{len(seen)}}")
            with closing(s.connect()) as con:
                n = con.execute("select count(*) from items").fetchone()[0]
                bad = [r[0] for r in con.execute("pragma integrity_check")] != ["ok"]
                if bad or n % 200 or not n:
                    sys.exit(f"damaged: {{n}}")
                seen.add(n)
        """
    )
    readers = [
        subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for _ in range(4)
    ]
    swaps = 0
    while any(r.poll() is None for r in readers):
        _fill(log, 200 * (swaps + 1), 200)
        store.rebuild(log)
        swaps += 1
    said = [r.communicate() for r in readers]
    assert [r.returncode for r in readers] == [0] * 4, said
    assert swaps > 1
    assert _beside(store) == []
