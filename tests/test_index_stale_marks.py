"""Any change in any shard makes the index behind (B-IDX-stale-per-shard).

It compared totals: the highest lamport, the bytes of all shards and how many there are.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing

import pytest

from ddflow.infra import store as S
from ddflow.infra.log import EventLog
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
    names, real = [], M.digest_of
    monkeypatch.setattr(M, "digest_of", lambda p: names.append(p.name) or real(p))
    return names


def _age(log, seconds=60):
    """As if the shards had been written a while ago."""
    for p in log.shards():
        os.utime(p, (time.time() - seconds,) * 2)
    time.sleep(M._SETTLED_NS * 1.5 / 1e9)  # `utime` itself moves the third time, ctime


def _two(log, repo):
    log.append("task.added", "T1", {"title": "alpha"})
    EventLog(repo, "agent-other").append("task.added", "T2", {"title": "later"})
    _age(log)


def test_an_unchanged_log_is_not_read(log, repo, cfg, looked_into):
    _two(log, repo)
    store = _built(log, repo, cfg)
    assert not store.stale(log) and looked_into == []


def test_only_a_shard_that_was_written_to_is_looked_into(log, repo, cfg, looked_into):
    _two(log, repo)
    store = _built(log, repo, cfg)
    os.utime(log.shard)  # a checkout or a copy that put the same bytes back
    assert not store.stale(log), "the same content is the same log"
    assert looked_into == [log.shard.name]


def test_another_size_needs_no_look_inside(log, repo, cfg, looked_into):
    _two(log, repo)
    store = _built(log, repo, cfg)
    log.append("task.added", "T3", {"title": "more"})
    assert store.stale(log) and looked_into == []


def test_a_shard_that_came_or_went_is_seen(log, repo, cfg):
    _two(log, repo)
    store = _built(log, repo, cfg)
    log.shard.rename(log.shard.with_name("agent-renamed.jsonl"))
    assert store.stale(log), "as many shards and bytes as before"


def test_a_rewrite_that_puts_every_time_back_but_ctime_is_seen(log, repo, cfg):
    _two(log, repo)
    store = _built(log, repo, cfg)
    st = log.shard.stat()
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"alpha"', b'"omega"'))
    os.utime(log.shard, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert store.stale(log)


def test_a_file_written_just_now_is_not_trusted_by_its_times(tmp_path):
    """A second write in the same tick of the clock would leave them as they are."""
    p = tmp_path / "s.jsonl"
    p.write_bytes(b"one\n")
    assert M.read_marked(p) == (b"one\n", "")
    mark = M.ShardMark(4, M.digest_of(p), "")
    p.write_bytes(b"two\n")
    assert M.moved({p.name: mark}, [p])
    time.sleep(M._SETTLED_NS * 1.5 / 1e9)
    assert M.read_marked(p)[1] == M.signature(p.stat())


def test_a_shard_written_while_it_is_read_has_no_signature(log, repo, monkeypatch):
    _two(log, repo)
    real = type(log.shard).read_bytes

    def written_meanwhile(path):
        data = real(path)
        path.write_bytes(data)
        return data

    monkeypatch.setattr(type(log.shard), "read_bytes", written_meanwhile)
    assert M.read_marked(log.shard)[1] == ""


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

    def no(_path):
        raise PermissionError

    monkeypatch.setattr(M, "digest_of", no)
    assert store.stale(log)


@pytest.mark.parametrize(
    "bad", ["", "[]", "{", json.dumps({"x.jsonl": "4"}), json.dumps({"x.jsonl": 7})]
)
def test_marks_that_do_not_add_up_are_no_marks(bad):
    rows = {S.META_MARK: json.dumps({"x.jsonl": 4}), S.META_SHARD_DIGESTS: bad}
    assert M.from_meta(rows) is None
