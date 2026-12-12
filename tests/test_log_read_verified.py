"""`EventLog.read_verified`: events with the exact consumed-prefix marks and digests."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from log_cache_support import _cold_cache, _no_version_stamp  # noqa: F401

from ddflow.infra.log import EventLog


class _Watched:
    """A lock that says when ``thread`` has come to take it."""

    def __init__(self, lock, thread, arrived) -> None:
        self.lock, self.thread, self.arrived = lock, thread, arrived

    def __enter__(self):
        if threading.current_thread() is self.thread:
            self.arrived.set()
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)


def _log(tmp_path) -> EventLog:
    log = EventLog(tmp_path, "a1")
    for i in range(3):
        log.append("task.added", f"T{i}", {"title": f"t{i}", "kind": "task"})
    return log


def test_marks_and_digests_describe_the_same_read(tmp_path):
    log = _log(tmp_path)
    events, marks, digests = log.read_verified()
    assert {e.subject for e in events} == {"T0", "T1", "T2"}
    assert [m[0] for m in marks] == list(digests)
    shard = next(p for p in log.shards() if p.name == marks[0][0])
    assert marks[0][1] == shard.stat().st_size and len(digests[marks[0][0]]) > 8


def test_an_unterminated_shard_is_counted_skipped(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    with shard.open("ab") as fh:
        fh.write(b'{"torn":')
    _events, marks, _digests = log.read_verified()
    assert log.skipped_lines == 1  # one torn line is one unparseable line, never two
    # the consumed prefix stops before the torn fragment, so a revalidation never covers it
    assert marks[0][1] < shard.stat().st_size


def test_a_complete_json_fragment_without_its_newline_is_counted_once(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    shard.write_bytes(shard.read_bytes().rstrip(b"\n"))  # parses cleanly, not yet committed
    events, marks, _digests = log.read_verified()
    assert log.skipped_lines == 1
    # every returned event is covered by the marks: the fragment is not verified history
    assert [e.subject for e in events] == ["T0", "T1"]
    assert marks[0][2] == events[-1].lamport
    # the ordinary read still shows it
    assert [e.subject for e in log.read_all()] == ["T0", "T1", "T2"]


def test_a_torn_copy_of_a_committed_event_stays_in_the_verified_read(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    last = shard.read_bytes().rstrip(b"\n").split(b"\n")[-1]
    (shard.parent / "a2.jsonl").write_bytes(last)  # a second copy, without its newline
    events, _marks, _digests = log.read_verified()
    assert [e.subject for e in events] == ["T0", "T1", "T2"]


def test_two_log_objects_of_one_directory_do_not_double_the_shared_parse(tmp_path, monkeypatch):
    from ddflow.infra.log import _read

    a = _log(tmp_path)
    a.read_all()  # warm the process-wide parse cache
    a.append("task.added", "T3", {"title": "t3", "kind": "task"})
    b = EventLog(tmp_path, "a1")
    real, entered = _read._license, []
    both = threading.Event()

    def license_together(*args):
        out = real(*args)
        entered.append(1)
        if len(entered) == 2:
            both.set()
        both.wait(0.5)  # unserialized readers meet here and then both extend the cached list
        return out

    monkeypatch.setattr(_read, "_license", license_together)
    threads = [threading.Thread(target=x.read_verified) for x in (a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    events, _skipped = a._read_shard(a.shards()[0])
    assert [e.subject for e in events] == ["T0", "T1", "T2", "T3"]


def test_each_unterminated_shard_is_counted_once(tmp_path):
    log = _log(tmp_path)
    EventLog(tmp_path, "a2").append("task.added", "U0", {"title": "u", "kind": "task"})
    torn, unended = sorted(log.shards())
    with torn.open("ab") as fh:
        fh.write(b'{"torn":')
    unended.write_bytes(unended.read_bytes().rstrip(b"\n"))
    log.read_verified()
    assert log.skipped_lines == 2


def test_concurrent_verified_reads_of_two_logs_each_get_their_own_marks(tmp_path):
    a, b = _log(tmp_path / "a"), _log(tmp_path / "b")
    for i in range(4):
        b.append("task.added", f"X{i}", {"title": "extra" * 30, "kind": "task"})
    want = {id(x): {p.name: p.stat().st_size for p in x.shards()} for x in (a, b)}
    errors: list[BaseException] = []
    out: list[tuple] = []

    def reader(log) -> None:
        try:
            for _ in range(15):
                out.append((log, *log.read_verified()))
                log.read_all()  # a plain read on the same object must not clobber the hand-over
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader, args=(x,)) for x in (a, b, a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(out) == 60
    assert want[id(a)] != want[id(b)]
    for log, _events, marks, digests in out:
        assert {m[0]: m[1] for m in marks} == want[id(log)] and list(digests) == [
            m[0] for m in marks
        ]


def test_encode_json_bounded_counts_encoded_bytes_and_refuses_over_budget():
    from ddflow.adapters import fs

    value = {"k": 'quote " \N{ROCKET}'}
    full = fs.encode_json_bounded(value, limit=1000, sort_keys=True)
    assert full is not None and full.isascii() and len(full.encode()) <= 1000
    assert fs.encode_json_bounded(value, limit=len(full) - 1) is None
    assert fs.encode_json_bounded(value, limit=len(full), sort_keys=True) == full


def test_another_logs_read_cannot_replace_this_logs_marks(tmp_path):
    a, b = _log(tmp_path / "a"), _log(tmp_path / "b")
    for i in range(5):
        b.append("task.added", f"X{i}", {"title": "extra" * 20, "kind": "task"})
    b.read_all()
    events, marks, _digests = a.read_verified()
    sizes = {p.name: p.stat().st_size for p in a.shards()}
    assert len(events) == 3 and {m[0]: m[1] for m in marks} == sizes
    assert sizes != {p.name: p.stat().st_size for p in b.shards()}


def test_plain_reads_leave_no_evidence_behind(tmp_path, monkeypatch):
    from ddflow.infra.log import _read_verified as RV

    log = _log(tmp_path)
    with log.shards()[0].open("ab") as fh:
        fh.write(b'{"torn":')
    real, built = RV._verified_stamps, []
    monkeypatch.setattr(RV, "_verified_stamps", lambda d: built.append(1) or real(d))
    log.read_verified()
    assert built == [1] and RV._HANDOFF.slot is None
    log.read_all()
    assert built == [1] and RV._HANDOFF.slot is None  # nothing built, nothing retained


def test_memo_eviction_waits_for_an_active_read(tmp_path, monkeypatch):
    from ddflow.infra.log import _memo
    from ddflow.infra.log._parse import _PARSE_CACHE

    log = _log(tmp_path)
    log.read_all()
    path = log.shards()[0]
    over = _memo._Over()
    over.paths.add(path)
    evict = threading.Thread(target=_memo._evict_over_ceiling, args=(over,))
    lock, arrived = _memo.READ_LOCK, threading.Event()
    monkeypatch.setattr(_memo, "READ_LOCK", _Watched(lock, evict, arrived))
    with lock:  # a read is in progress
        evict.start()
        assert arrived.wait(30)  # the eviction has come to the lock
        assert evict.is_alive() and path in _PARSE_CACHE
    evict.join()
    assert path not in _PARSE_CACHE


def test_a_shared_read_memo_cannot_leave_the_verified_read_without_evidence(tmp_path):
    from ddflow.infra.log._memo import _READ_MEMO

    class Reinserted(dict):
        def pop(self, *_args):  # another task puts its entry back right after the eviction
            return None

    log = _log(tmp_path)
    with log.shards()[0].open("ab") as fh:
        fh.write(b'{"torn":')
    token = _READ_MEMO.set(Reinserted())
    try:
        log.read_all(snapshot=False)
        events, marks, digests = log.read_verified()
    finally:
        _READ_MEMO.reset(token)
    assert [e.subject for e in events] == ["T0", "T1", "T2"]
    assert [m[0] for m in marks] == list(digests) == [p.name for p in log.shards()]
    assert log.skipped_lines == 1


def test_a_plain_read_cannot_erase_the_skipped_count_of_a_verified_read(tmp_path, monkeypatch):
    from ddflow.infra.log import _read
    from ddflow.infra.log import _read_verified as RV

    log = _log(tmp_path)
    with log.shards()[0].open("ab") as fh:
        fh.write(b"not json\n")
    real, seen = RV._unterminated_shards, []
    other = threading.Thread(target=log.read_all)
    arrived, release = threading.Event(), threading.Event()
    monkeypatch.setattr(_read, "READ_LOCK", _Watched(_read.READ_LOCK, other, arrived))
    discard = log._discard_disabled_snapshots  # called right after the count is reset

    def hold_the_plain_read():
        if threading.current_thread() is other:
            arrived.set()
            release.wait(5)
        discard()

    def with_a_plain_read_waiting(*args):
        other.start()
        # it has come to the lock, or (the regression) reset the count without it
        assert arrived.wait(30)
        seen.append(log.skipped_lines)
        release.set()
        return real(*args)

    monkeypatch.setattr(log, "_discard_disabled_snapshots", hold_the_plain_read)
    monkeypatch.setattr(RV, "_unterminated_shards", with_a_plain_read_waiting)
    log.read_verified()
    other.join()
    assert seen == [1]


def test_an_unterminated_line_reusing_a_committed_id_never_replaces_it(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    first = json.loads(shard.read_bytes().split(b"\n")[0])
    forged = first | {"subject": "FORGED", "lamport": 0}  # same id, sorts before the original
    with shard.open("ab") as fh:
        fh.write(json.dumps(forged).encode())
    events, _marks, _digests = log.read_verified()
    assert [e.subject for e in events] == ["T0", "T1", "T2"]


def test_a_fragment_completed_after_the_parse_is_still_reported(tmp_path, monkeypatch):
    from ddflow.infra.log import _read_verified as RV

    log = _log(tmp_path)
    shard = log.shards()[0]
    shard.write_bytes(shard.read_bytes().rstrip(b"\n"))
    real = RV._unterminated_shards

    def writer_finishes_first(*args):
        with shard.open("ab") as fh:
            fh.write(b"\n")
        return real(*args)

    monkeypatch.setattr(RV, "_unterminated_shards", writer_finishes_first)
    events, _marks, _digests = log.read_verified()
    assert [e.subject for e in events] == ["T0", "T1"] and log.skipped_lines == 1


def test_the_verified_mark_equals_the_log_mark_when_the_last_line_is_not_the_newest(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    first, second, third = shard.read_bytes().splitlines(keepends=True)
    shard.write_bytes(first + third + second)  # as a union merge of two writers can leave it
    events, marks, _digests = log.read_verified()
    assert [tuple(m) for m in marks] == list(log.mark(clock=True).shards)
    assert marks[0][2] < max(e.lamport for e in events)  # not the shard maximum


@pytest.mark.parametrize(
    "last_line",
    [
        b"not json",
        b"123",
        b'{"lamport": 9}',
        b'{"torn{"lamport": 2}',
        b"not json\n\n  ",
        b'{"lamport": 1e999}',
    ],
)
def test_the_verified_mark_follows_mark_on_a_last_line_that_is_no_event(tmp_path, last_line):
    log = _log(tmp_path)
    with log.shards()[0].open("ab") as fh:
        fh.write(last_line + b"\n")
    _events, marks, _digests = log.read_verified()
    assert log.skipped_lines >= 1
    assert [tuple(m) for m in marks] == list(log.mark(clock=True).shards)


def test_the_verified_mark_is_of_the_committed_prefix_not_of_a_torn_tail(tmp_path):
    log = _log(tmp_path)
    shard = log.shards()[0]
    committed = log.mark(clock=True).shards[0]
    with shard.open("ab") as fh:
        fh.write(b'{"lamport": 9}')  # no newline: not committed
    _events, marks, _digests = log.read_verified()
    assert [tuple(m) for m in marks] == [committed]


def test_an_append_between_the_parse_and_the_evidence_does_not_reach_the_mark(
    tmp_path, monkeypatch
):
    from ddflow.infra.log import _read_verified as RV

    log = _log(tmp_path)
    before = log.mark(clock=True).shards[0]
    real = RV._verified_stamps

    def append_then_stamp(deltas):
        log.append("task.added", "T3", {"title": "t3", "kind": "task"})
        return real(deltas)

    monkeypatch.setattr(RV, "_verified_stamps", append_then_stamp)
    events, marks, _digests = log.read_verified()
    assert [e.subject for e in events] == ["T0", "T1", "T2"]
    assert [tuple(m) for m in marks] == [before] != list(log.mark(clock=True).shards)


@pytest.mark.parametrize("replacement", [None, b'{"lamport": 99}\n'], ids=["unlinked", "rewritten"])
def test_the_verified_mark_comes_from_the_bytes_that_were_parsed(
    tmp_path, monkeypatch, replacement
):
    from ddflow.infra.log import _read_verified as RV

    log = _log(tmp_path)
    shard = log.shards()[0]
    before = log.mark(clock=True).shards[0]
    real = RV._verified_stamps

    def change_then_stamp(deltas):
        shard.unlink()
        if replacement is not None:
            shard.write_bytes(replacement)
        return real(deltas)

    monkeypatch.setattr(RV, "_verified_stamps", change_then_stamp)
    _events, marks, _digests = log.read_verified()
    assert [tuple(m) for m in marks] == [before]


@pytest.mark.parametrize("chunk", [7, 1 << 20])
@pytest.mark.parametrize("length", [10, 5000, 70_000], ids=["short", "windows", "oversize"])
def test_the_verified_mark_of_a_cached_prefix_follows_mark(tmp_path, monkeypatch, chunk, length):
    from ddflow.infra.log import _parse

    monkeypatch.setattr(_parse, "_READ_CHUNK", chunk)
    log = _log(tmp_path)
    log.append("task.added", "T3", {"title": "x" * length, "kind": "task"})
    expected = list(log.mark(clock=True).shards)
    cold = log.read_verified()[1]
    cached = log.read_verified()[1]  # nothing new: the line comes from the re-hashed prefix
    assert [tuple(m) for m in cold] == [tuple(m) for m in cached] == expected


def test_the_verified_mark_of_a_snapshot_seeded_shard_follows_mark(tmp_path, monkeypatch):
    from ddflow.core import digest as D
    from ddflow.infra.log import _parse

    log = _log(tmp_path)
    shard = log.shards()[0]
    events = log.read_verified()[0]
    expected = list(log.mark(clock=True).shards)
    data = shard.read_bytes()
    _parse.clear_parse_cache()
    entry = (len(data), D.content_digest(data), 0, [_parse._event_tuple(e) for e in events])
    _parse._SNAPSHOTS[log.dir] = {shard.name: entry}
    monkeypatch.setattr(log, "_snapshot_enabled", lambda: True)
    marks = log.read_verified(snapshot=True)[1]
    assert not _parse._SNAPSHOTS[log.dir]  # the entry was used
    assert [tuple(m) for m in marks] == expected
