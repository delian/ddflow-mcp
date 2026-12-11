"""`EventLog.read_verified`: events with the exact consumed-prefix marks and digests."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from log_cache_support import _cold_cache, _no_version_stamp  # noqa: F401

from ddflow.infra.log import EventLog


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
    assert log.skipped_lines >= 1
    # the consumed prefix stops before the torn fragment, so a revalidation never covers it
    assert marks[0][1] < shard.stat().st_size


def test_concurrent_verified_reads_each_get_their_own_marks(tmp_path):
    log = _log(tmp_path)
    errors: list[BaseException] = []
    out: list[tuple] = []

    def reader() -> None:
        try:
            for _ in range(20):
                out.append(log.read_verified())
                log.read_all()  # a plain read on the same object must not clobber the hand-over
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(out) == 80
    for events, marks, digests in out:
        assert len(events) == 3 and [m[0] for m in marks] == list(digests)
        assert max(e.lamport for e in events) == max(m[2] for m in marks)


def test_encode_json_bounded_counts_encoded_bytes_and_refuses_over_budget():
    from ddflow.adapters import fs

    value = {"k": 'quote " \N{ROCKET}'}
    full = fs.encode_json_bounded(value, limit=1000, sort_keys=True)
    assert full is not None and full.isascii() and len(full.encode()) <= 1000
    assert fs.encode_json_bounded(value, limit=len(full) - 1) is None
    assert fs.encode_json_bounded(value, limit=len(full), sort_keys=True) == full


def test_another_logs_read_cannot_replace_this_logs_marks(tmp_path):
    a, b = _log(tmp_path / "a"), _log(tmp_path / "b")
    b.append("task.added", "T9", {"title": "extra", "kind": "task"})
    _a_events, a_marks, _ = a.read_verified()
    b.read_all()
    a.read_all()
    b.read_all()
    again_events, again_marks, _ = a.read_verified()
    assert again_marks == a_marks and len(again_events) == 3
