"""Any change in any shard makes the index behind (B-IDX-stale-per-shard).

It compared totals: the highest lamport, the bytes of all shards and how many there are.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

import pytest

from ddflow.infra import store as S
from ddflow.infra.log import EventLog
from ddflow.infra.store import _projection
from ddflow.infra.store import _shardmarks as M


def _shards(log):
    return {p.name: p for p in log.shards()}


def _built(log, repo, cfg):
    store = S.Store(repo, cfg)
    store.rebuild(log)
    assert not store.stale(log)
    return store


def test_a_rewrite_of_the_same_size_is_seen(log, repo, cfg):
    """The sanctioned redaction, or a hand edit, of an earlier line."""
    log.append("task.added", "T1", {"title": "alpha"})
    log.append("task.added", "T2", {"title": "later"})
    store = _built(log, repo, cfg)
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    assert store.stale(log)
    store.ensure(log)
    assert store.query("select title from items where id='T1'")[0]["title"] == "omega"


def test_one_shard_loses_the_bytes_another_gains(log, repo, cfg):
    other = EventLog(repo, "agent-other")
    log.append("task.added", "T1", {"title": "x" * 40})
    other.append("task.added", "T2", {"title": "y" * 40})
    log.append("task.added", "T3", {"title": "last"})
    store = _built(log, repo, cfg)
    log.shard.write_bytes(log.shard.read_bytes().replace(b"x" * 40, b"x" * 30))
    other.shard.write_bytes(other.shard.read_bytes().replace(b"y" * 40, b"y" * 50))
    assert store.stale(log)
    store.ensure(log)
    assert {r["id"]: len(r["title"]) for r in store.query("select id, title from items")} == {
        "T1": 30, "T2": 50, "T3": 4}  # fmt: skip


@pytest.fixture
def looked_into(monkeypatch):
    """The shards whose content was read to answer `stale`."""
    names, real = [], M.read_marked
    monkeypatch.setattr(M, "read_marked", lambda p, now: names.append(p.name) or real(p, now))
    return names


@pytest.fixture
def later(monkeypatch):
    """Move the file system's clock on, as if the files had been left alone meanwhile."""
    ahead, real = [0], M.file_clock
    monkeypatch.setattr(M, "file_clock", lambda i: real(i) + ahead[0])
    monkeypatch.setattr(_projection, "file_clock", M.file_clock)
    return lambda seconds: ahead.__setitem__(0, ahead[0] + int(seconds * 1e9))


def _two(log, repo):
    log.append("task.added", "T1", {"title": "alpha"})
    EventLog(repo, "agent-other").append("task.added", "T2", {"title": "later"})


def test_an_unchanged_log_is_not_read(log, repo, cfg, looked_into, later):
    _two(log, repo)
    later(60)
    store = _built(log, repo, cfg)
    looked_into.clear()
    assert not store.stale(log) and looked_into == []


def test_only_a_shard_that_was_written_to_is_looked_into(log, repo, cfg, looked_into, later):
    _two(log, repo)
    later(60)
    store = _built(log, repo, cfg)
    looked_into.clear()
    os.utime(log.shard)  # a checkout or a copy that put the same bytes back
    assert not store.stale(log), "the same content is the same log"
    assert looked_into == [log.shard.name]


def test_another_size_needs_no_look_inside(log, repo, cfg, looked_into, later):
    _two(log, repo)
    later(60)
    store = _built(log, repo, cfg)
    looked_into.clear()
    log.append("task.added", "T3", {"title": "more"})
    assert store.stale(log) and looked_into == []


def test_a_shard_that_came_or_went_is_seen(log, repo, cfg):
    _two(log, repo)
    store = _built(log, repo, cfg)
    log.shard.rename(log.shard.with_name("agent-renamed.jsonl"))
    assert store.stale(log), "as many shards and bytes as before"


def test_a_rewrite_that_puts_every_time_back_but_ctime_is_seen(log, repo, cfg, later):
    _two(log, repo)
    later(60)
    store = _built(log, repo, cfg)
    st = log.shard.stat()
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    os.utime(log.shard, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert store.stale(log)


def test_a_rewrite_in_the_same_tick_of_the_file_clock_is_seen(log, repo, cfg, monkeypatch):
    """However long the tick is and whatever this machine's own clock says: built and rewritten
    within it, every time and the inode stay as they were."""
    _two(log, repo)
    st = log.shard.stat()
    monkeypatch.setattr(M, "signature", lambda _st: "tick/tick/inode")
    for clock in (M, _projection):
        monkeypatch.setattr(clock, "file_clock", lambda _i: max(st.st_mtime_ns, st.st_ctime_ns))
    store = _built(log, repo, cfg)
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    assert store.stale(log)


def test_the_file_clock_is_the_file_systems_and_leaves_nothing(tmp_path):
    index = tmp_path / "index.db-x"
    first = M.file_clock(index)
    (tmp_path / "f").write_text("x")
    assert first <= (tmp_path / "f").stat().st_mtime_ns <= M.file_clock(index)
    assert [p.name for p in tmp_path.iterdir()] == ["f"]
    assert M.file_clock(tmp_path / "none" / "index.db-x") == 0, "not to be asked: nothing is told"


def test_an_index_built_right_after_an_append_looks_inside_once(log, repo, cfg, looked_into, later):
    """The usual order: a command appends, and the search after it builds the index, here within
    one tick of the file clock."""
    _two(log, repo)
    later(-60)
    store = _built(log, repo, cfg)
    later(120)
    looked_into.clear()
    assert not store.stale(log) and sorted(looked_into) == sorted(p.name for p in log.shards())
    looked_into.clear()
    assert not store.stale(log) and looked_into == [], "what was confirmed is remembered"
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    assert store.stale(log), "and a rewrite is still seen"


@pytest.mark.parametrize("junk", ["", "[]", "{", '{"agent-test.jsonl": ["wrong", "0/0/0"]}'])
def test_what_was_remembered_is_only_a_hint(log, repo, cfg, later, junk):
    _two(log, repo)
    later(-60)
    store = _built(log, repo, cfg)
    later(120)
    M.Confirmed(store.path).path.write_text(junk)
    assert not store.stale(log)
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    M.Confirmed(store.path).path.write_text(junk)
    assert store.stale(log)


def test_an_index_that_is_removed_takes_its_companions_along(tmp_path, monkeypatch):
    monkeypatch.setenv("DDFLOW_INDEX_MAX_FILES", "1")
    keep, old = (tmp_path / f"index.db-{c * 16}" for c in "ab")
    for f in (keep, old, M.Confirmed(old).path):
        f.write_bytes(b"x")
    S.collect_over_cap(tmp_path, keep.name)
    assert [p.name for p in tmp_path.iterdir()] == [keep.name]


def test_a_shard_written_while_it_is_read_has_no_signature(log, repo, monkeypatch, later):
    _two(log, repo)
    later(60)
    real = type(log.shard).read_bytes

    def written_meanwhile(path):
        data = real(path)
        path.write_bytes(data)
        return data

    monkeypatch.setattr(type(log.shard), "read_bytes", written_meanwhile)
    assert M.read_marked(log.shard, M.file_clock(repo / "i"))[1] == ""


def test_an_index_from_before_the_signatures_is_brought_up_to_date_once(log, repo, cfg):
    _two(log, repo)
    store = _built(log, repo, cfg)
    with closing(sqlite3.connect(store.path)) as con, con:
        con.execute("delete from meta where k = ?", (M.META_SIGNATURES,))
    assert store.stale(log)
    store.ensure(log)
    assert not store.stale(log)


def test_a_shard_that_cannot_be_read_is_not_current(log, repo, cfg, monkeypatch):
    _two(log, repo)
    store = _built(log, repo, cfg)
    os.utime(log.shard)

    def no(_path, _now):
        raise PermissionError

    monkeypatch.setattr(M, "read_marked", no)
    assert store.stale(log)


@pytest.mark.parametrize("sizes", ["[]", "7", "null", '"x"'])
def test_marks_that_are_no_table_are_no_marks_and_the_index_is_built_again(log, repo, cfg, sizes):
    _two(log, repo)
    store = _built(log, repo, cfg)
    with closing(sqlite3.connect(store.path)) as con, con:
        con.execute("update meta set v = ? where k = ?", (sizes, S.META_MARK))
        con.execute("update meta set v = '{}' where k = ?", (S.META_SHARD_DIGESTS,))
    assert store.stale(log)
    store.ensure(log)
    assert not store.stale(log)


@pytest.mark.parametrize(
    "bad", ["", "[]", "{", json.dumps({"x.jsonl": "4"}), json.dumps({"x.jsonl": 7})]
)
def test_marks_that_do_not_add_up_are_no_marks(bad):
    rows = {S.META_MARK: json.dumps({"x.jsonl": 4}), S.META_SHARD_DIGESTS: bad}
    assert M.from_meta(rows) is None
