"""B7db9dbf0f6: the one-time compaction of old lease.renewed runs is fold-equivalent and reversible."""

from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

import pytest

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import logcompact as C
from ddflow.services import logfixture

NOW = 1_900_000_000.0


def _log(tmp_path: Path, n: int, seed: int) -> EventLog:
    logfixture.generate(tmp_path / ".ddflow" / "events", n, seed=seed, beat_gap_s=20.0, beats=30)
    return EventLog(tmp_path)


def _shards(tmp_path: Path) -> dict[str, bytes]:
    return {
        p.name: p.read_bytes() for p in sorted((tmp_path / ".ddflow" / "events").glob("*.jsonl"))
    }


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_compacted_log_folds_to_the_same_lease_state(tmp_path, seed):
    log = _log(tmp_path, 3000, seed)
    events = log.read_all()
    p = C.plan(events, "9999")  # everything counts as old
    assert p.dropped > 100
    before = C.lease_state(events)
    lines = C._shard_lines(log)
    _, rewritten = C._rewrites(lines, events, p, "")
    assert C._compacted_state(lines, rewritten) == before
    # and the whole item state, not only the lease fields
    kept = [
        C.summary_of(e, 1, 0.0, "", "") if (e.id or e.compute_id()) in p.summarize else e
        for e in events
        if (e.id or e.compute_id()) not in p.drop
    ]
    assert repr(fold(kept, strict=False).items) == repr(fold(events, strict=False).items)


def test_recent_renewals_are_left_alone(tmp_path):
    events = _log(tmp_path, 1500, 1).read_all()
    assert C.plan(events, "0000").dropped == 0


def test_dry_run_writes_nothing_and_reports(tmp_path):
    log = _log(tmp_path, 2000, 1)
    before = _shards(tmp_path)
    out = C.report(log, older_than_s=-1e12)  # a cutoff in the far future: all old
    assert out["lease_state_equal"] is True and out["dropped"] > 0
    assert out["events_after"] == out["events"] - out["dropped"]
    assert _shards(tmp_path) == before and not (tmp_path / ".ddflow" / "archive").exists()


def test_apply_shrinks_the_log_and_restore_is_byte_identical(tmp_path):
    log = _log(tmp_path, 2500, 2)
    before = _shards(tmp_path)
    state = C.lease_state(log.read_all())
    items = repr(fold(log.read_all(), strict=False).items)
    n_before = len(log.read_all())
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    assert out["dropped"] > 0
    after = _shards(tmp_path)
    assert sum(map(len, after.values())) < sum(map(len, before.values()))
    log2 = EventLog(tmp_path)
    events = log2.read_all()
    assert len(events) == n_before - out["dropped"] and C.lease_state(events) == state
    assert repr(fold(events, strict=False).items) == items  # the whole state, from the real output
    assert any("compacted" in e.data for e in events)
    assert all(e.id == e.compute_id() for e in events)  # verify still holds
    assert C.apply(log2, older_than_s=-1e12, now=NOW)["dropped"] == 0  # idempotent
    assert C.restore(log2, tmp_path / out["archive"])["restored"] == out["dropped"]
    assert _shards(tmp_path) == before


def test_restore_keeps_events_appended_after_the_compaction(tmp_path):
    log = _log(tmp_path, 1500, 3)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    EventLog(tmp_path, "late").append("task.added", "LATE", {"title": "t"})
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert any(e.subject == "LATE" for e in EventLog(tmp_path).read_all())


def test_restore_refuses_a_tampered_archive(tmp_path):
    log = _log(tmp_path, 1500, 3)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    arch.write_text(arch.read_text().replace("lease.renewed", "lease.xenewed", 1))
    with pytest.raises(RuntimeError):
        C.restore(EventLog(tmp_path), arch)


def test_cli_refuses_without_yes(tmp_path):
    _log(tmp_path, 500, 1)
    assert C.main(["--root", str(tmp_path), "apply"]) == 3
    assert C.main(["--root", str(tmp_path), "plan", "--no-verify"]) == 0
    assert C.main(["--root", str(tmp_path), "apply", "--yes", "--older-than-s", "99999999999"]) == 2


def test_a_second_restore_is_refused_and_inserts_nothing(tmp_path):
    log = _log(tmp_path, 1500, 3)
    before = _shards(tmp_path)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    C.restore(EventLog(tmp_path), arch)
    with pytest.raises(RuntimeError, match="cannot read compaction archive"):
        C.restore(EventLog(tmp_path), arch)
    assert _shards(tmp_path) == before


def test_a_summary_in_a_shard_with_no_dropped_line_is_still_written(tmp_path):
    """A run's last renewal lives in another shard than the lines dropped before it: the shard
    that only gains the summary has the same line count and must still be rewritten."""
    log = EventLog(tmp_path, "a")
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    from ddflow.config import Config
    from ddflow.services import leases as L

    L.acquire(log, Config.load(tmp_path), "T1", holder="a")
    log.append("lease.renewed", "T1", {"at": 1.0, "holder": "a"})
    log.append("lease.renewed", "T1", {"at": 2.0, "holder": "a"})
    # the second renewal is the run's summary; move it to a shard of its own
    shard = log.shard
    lines = shard.read_text().splitlines()
    other = shard.with_name("b.jsonl")
    other.write_text(lines[-1] + "\n")
    before_count = len(other.read_text().splitlines())
    shard.write_text("\n".join(lines[:-1]) + "\n")
    log2 = EventLog(tmp_path)
    out = C.apply(log2, older_than_s=-1e12, now=NOW)
    assert out["summaries"] == 1
    assert "compacted" in other.read_text()
    assert len(other.read_text().splitlines()) == before_count


def test_restore_refuses_a_shard_name_the_log_does_not_have(tmp_path):
    log = _log(tmp_path, 1500, 3)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    arch.write_text(
        arch.read_text().replace('"lines_before": {', '"lines_before": {"../evil.jsonl": 0, ', 1)
    )
    with pytest.raises(RuntimeError):
        C.restore(EventLog(tmp_path), arch)
    assert not (tmp_path / ".ddflow" / "evil.jsonl").exists()


def test_two_compactions_in_one_second_keep_both_archives(tmp_path):
    log = _log(tmp_path, 2500, 2)
    first = C.apply(log, older_than_s=-1e12, now=NOW)
    elog = EventLog(tmp_path, "late")
    elog.append("task.added", "T9", {"title": "t", "globs": ["z.py"]})
    from ddflow.config import Config
    from ddflow.services import leases as L

    L.acquire(elog, Config.load(tmp_path), "T9", holder="late")
    for at in (1.0, 2.0, 3.0):
        elog.append("lease.renewed", "T9", {"at": at, "holder": "late"})
    second = C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
    assert second["dropped"] > 0 and second["archive"] != first["archive"]
    assert (tmp_path / first["archive"]).exists() and (tmp_path / second["archive"]).exists()


def test_restore_after_an_apply_that_died_between_shards(tmp_path):
    log = _log(tmp_path, 2500, 2)
    before = _shards(tmp_path)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    after = _shards(tmp_path)
    changed = [n for n in after if after[n] != before[n]]
    assert len(changed) >= 2
    # one shard is back to its original bytes, as if the process died before rewriting it
    (tmp_path / ".ddflow" / "events" / changed[0]).write_bytes(before[changed[0]])
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert _shards(tmp_path) == before


def test_lines_written_without_an_id_compact_and_restore_byte_for_byte(tmp_path):
    import json as _json

    _log(tmp_path, 1200, 1)
    for shard in (tmp_path / ".ddflow" / "events").glob("*.jsonl"):
        out = []
        for line in shard.read_text().splitlines():
            d = _json.loads(line)
            if d["kind"] == "lease.renewed":
                d.pop("id")
            out.append(_json.dumps(d, sort_keys=True))
        shard.write_text("\n".join(out) + "\n")
    before = _shards(tmp_path)
    log = EventLog(tmp_path)
    assert C.report(log, older_than_s=-1e12)["lease_state_equal"] is True
    done = C.apply(log, older_than_s=-1e12, now=NOW)
    assert done["dropped"] > 0 and _shards(tmp_path) != before
    C.restore(EventLog(tmp_path), tmp_path / done["archive"])
    assert _shards(tmp_path) == before


def test_a_shard_made_only_of_dropped_lines_restores_byte_for_byte(tmp_path):
    log = EventLog(tmp_path, "a")
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    from ddflow.config import Config
    from ddflow.services import leases as L

    L.acquire(log, Config.load(tmp_path), "T1", holder="a")
    for at in (1.0, 2.0, 3.0):
        log.append("lease.renewed", "T1", {"at": at, "holder": "a"})
    events = tmp_path / ".ddflow" / "events"
    lines = log.shard.read_text().splitlines()
    (events / "b.jsonl").write_text("\n".join(lines[-3:-1]) + "\n")  # two renewals: all dropped
    log.shard.write_text("\n".join([*lines[:-3], lines[-1]]) + "\n")  # the last one: the summary
    before = _shards(tmp_path)
    out = C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
    assert out["dropped"] == 2 and (events / "b.jsonl").read_bytes() == b""
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert _shards(tmp_path) == before


def test_restoring_an_older_archive_before_a_newer_one_is_refused(tmp_path, monkeypatch):
    log = _log(tmp_path, 2500, 2)
    before = _shards(tmp_path)
    stamps = sorted(e.ts for e in log.read_all() if e.kind == "lease.renewed")
    cut = {"ts": stamps[len(stamps) // 2]}
    monkeypatch.setattr(C, "_iso_cutoff", lambda *_a: cut["ts"])
    first = C.apply(log, now=NOW)  # only the older half of the renewals
    after = _shards(tmp_path)
    assert first["dropped"] > 0
    cut["ts"] = "9999"
    second = C.apply(EventLog(tmp_path), now=NOW + 1)  # then the rest
    mid_state = _shards(tmp_path)
    assert second["dropped"] > 0 and mid_state != after
    with pytest.raises(RuntimeError):
        C.restore(EventLog(tmp_path), tmp_path / first["archive"])
    assert _shards(tmp_path) == mid_state
    C.restore(EventLog(tmp_path), tmp_path / second["archive"])
    C.restore(EventLog(tmp_path), tmp_path / first["archive"])
    assert _shards(tmp_path) == before


def test_a_malformed_or_empty_archive_is_refused_cleanly(tmp_path):
    log = _log(tmp_path, 300, 1)
    before = _shards(tmp_path)
    head = '{"kind": "compaction.archive", "lines_before": {}}\n'
    for text in (
        "",
        "\n\n",
        "{not json\n",
        "[]\n",
        head + '{"id": "abc"}\n',
        head + "5\n",
        head + "{}\n",
        '{"kind": "compaction.archive", "lines_before": []}\n',
        '{"kind": "compaction.archive", "lines_before": {"a.jsonl": "x"}}\n',
    ):
        bad = tmp_path / "bad.jsonl"
        bad.write_text(text)
        with pytest.raises(RuntimeError):
            C.restore(log, bad)
        assert _shards(tmp_path) == before


def test_an_archive_cut_short_of_its_recorded_entries_is_refused(tmp_path):
    log = _log(tmp_path, 2500, 2)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    archive = tmp_path / out["archive"]
    lines = archive.read_text(encoding="utf-8").splitlines(keepends=True)
    assert json.loads(lines[0])["entries"] == len(lines) - 1
    assert out["dropped"] + out["summaries"] == len(lines) - 1
    after = _shards(tmp_path)
    for cut in (lines[:-1], [lines[0], *lines[2:]]):
        archive.write_text("".join(cut), encoding="utf-8")
        with pytest.raises(RuntimeError, match="entries"):
            C.restore(log, archive)
        assert _shards(tmp_path) == after


def test_a_line_holding_a_unicode_line_separator_survives_apply_and_restore(tmp_path):
    _log(tmp_path, 1500, 3)
    shard = next((tmp_path / ".ddflow" / "events").glob("*.jsonl"))
    lines = shard.read_text().split("\n")[:-1]
    import json as _json

    d = _json.loads(lines[0])
    d["data"]["note"] = "a\u2028b"
    lines[0] = _json.dumps(d, sort_keys=True, ensure_ascii=False)
    shard.write_text("\n".join(lines) + "\n", encoding="utf-8")
    before = _shards(tmp_path)
    out = C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
    assert out["dropped"] > 0 and _shards(tmp_path) != before  # the shard really was rewritten
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert _shards(tmp_path) == before
    assert "\u2028" in next((tmp_path / ".ddflow" / "events").glob("*.jsonl")).read_text(
        encoding="utf-8"
    )


def test_an_entry_with_a_malformed_shard_or_line_is_refused(tmp_path):
    import json as _json

    log = _log(tmp_path, 1500, 3)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    rows = arch.read_text().splitlines()
    for field, bad in (("shard", None), ("line", "3")):
        e = _json.loads(rows[1])
        e[field] = bad
        arch.write_text("\n".join([rows[0], _json.dumps(e), *rows[2:]]) + "\n")
        with pytest.raises(RuntimeError):
            C.restore(EventLog(tmp_path), arch)


def test_restore_refuses_while_a_newer_compaction_is_unrestored(tmp_path):
    log = _log(tmp_path, 2500, 2)
    first = C.apply(log, older_than_s=-1e12, now=NOW)
    elog = EventLog(tmp_path, "late")
    elog.append("task.added", "T9", {"title": "t", "globs": ["z.py"]})
    from ddflow.config import Config
    from ddflow.services import leases as L

    L.acquire(elog, Config.load(tmp_path), "T9", holder="late")
    for at in (1.0, 2.0, 3.0, 4.0):
        elog.append("lease.renewed", "T9", {"at": at, "holder": "late"})
    second = C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)  # same second: "-2"
    assert second["dropped"] > 0 and second["archive"] != first["archive"]
    mid = _shards(tmp_path)
    with pytest.raises(RuntimeError, match="newest archive first"):
        C.restore(EventLog(tmp_path), tmp_path / first["archive"])
    assert _shards(tmp_path) == mid
    C.restore(EventLog(tmp_path), tmp_path / second["archive"])
    C.restore(EventLog(tmp_path), tmp_path / first["archive"])


def test_a_torn_utf8_tail_and_a_misplaced_entry_are_clean_refusals(tmp_path):
    import json as _json

    log = _log(tmp_path, 800, 1)
    shard = next((tmp_path / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("ab") as fh:
        fh.write(b'{"kind":"x","note":"caf\xc3')
    with pytest.raises(RuntimeError):
        C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
    shard.write_bytes(shard.read_bytes()[: -len(b'{"kind":"x","note":"caf\xc3')])
    out = C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    rows = arch.read_text().splitlines()
    for bad in ({"line": -1}, {"line": 10**9}, {"shard": "nope.jsonl"}):
        e = _json.loads(rows[1])
        e.update(bad)
        arch.write_text("\n".join([rows[0], _json.dumps(e), *rows[2:]]) + "\n")
        with pytest.raises(RuntimeError):
            C.restore(EventLog(tmp_path), arch)
    assert log


def test_restore_checks_for_a_newer_compaction_inside_the_log_transaction(tmp_path, monkeypatch):
    """A compaction that lands while restore waits for the log lock must win the ordering."""
    log = _log(tmp_path, 2500, 2)
    before = _shards(tmp_path)
    cut = {"ts": sorted(e.ts for e in log.read_all() if e.kind == "lease.renewed")[750]}
    monkeypatch.setattr(C, "_iso_cutoff", lambda *_a: cut["ts"])
    first = C.apply(log, now=NOW)
    assert first["dropped"] > 0
    cut["ts"] = "9999"
    real_transaction = log.transaction
    entered_transaction = threading.Event()
    observed_lock_state = []
    original_guard = C._unrestored_after

    def observe_guard(archive):
        observed_lock_state.append(entered_transaction.is_set())
        return original_guard(archive)

    monkeypatch.setattr(C, "_unrestored_after", observe_guard)
    waiting = threading.Event()
    acquire = threading.Event()

    @contextlib.contextmanager
    def deferred_transaction():
        waiting.set()  # the newer compaction can legally land before the log lock is ours
        assert acquire.wait(timeout=5), "timed out before test releases restore"
        with real_transaction():
            entered_transaction.set()
            yield

    result = []

    def older_restore():
        monkeypatch.setattr(log, "transaction", deferred_transaction)
        try:
            result.append(C.restore(log, tmp_path / first["archive"]))
        except RuntimeError as exc:
            result.append(exc)

    worker = threading.Thread(target=older_restore)
    worker.start()
    try:
        assert waiting.wait(timeout=5), "restore never reached the transaction boundary"
        second = C.apply(EventLog(tmp_path), now=NOW + 1)
        assert second["dropped"] > 0
        mid = _shards(tmp_path)
    finally:
        acquire.set()
        worker.join(timeout=5)
    assert not worker.is_alive(), "restore did not finish after releasing the transaction"
    assert observed_lock_state[0] is True, "the newer-archive check ran before locking the log"
    assert isinstance(result[0], RuntimeError), result
    assert "newest archive first" in str(result[0])
    assert _shards(tmp_path) == mid

    C.restore(EventLog(tmp_path), tmp_path / second["archive"])
    C.restore(EventLog(tmp_path), tmp_path / first["archive"])
    assert _shards(tmp_path) == before


def test_same_second_archive_suffixes_sort_numerically(tmp_path):
    """`-10` is newer than `-9`: out-of-order protection must not use plain text order."""
    archive = tmp_path / "archive"
    archive.mkdir()
    for suffix in ("", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9", "-10"):
        path = archive / f"{C.ARCHIVE_PREFIX}2030-01-01T00:00:00{suffix}.jsonl"
        path.write_text(
            '{"kind":"compaction.archive","lines_before":{},"after":{}}', encoding="utf-8"
        )  # valid legacy header without seq

    ninth = archive / f"{C.ARCHIVE_PREFIX}2030-01-01T00:00:00-9.jsonl"
    tenth = archive / f"{C.ARCHIVE_PREFIX}2030-01-01T00:00:00-10.jsonl"
    assert C._unrestored_after(ninth) == [tenth]
    assert C._unrestored_after(tenth) == []


def test_restore_order_follows_the_recorded_sequence_not_the_file_name(tmp_path):
    """A clock that stepped backwards names the later compaction earlier: the sequence rules."""
    log = _log(tmp_path, 2500, 2)
    first = C.apply(log, older_than_s=-1e12, now=NOW + 86400)  # named later ...
    elog = EventLog(tmp_path, "late")
    elog.append("task.added", "T9", {"title": "t", "globs": ["z.py"]})
    from ddflow.config import Config
    from ddflow.services import leases as L

    L.acquire(elog, Config.load(tmp_path), "T9", holder="late")
    for at in (1.0, 2.0, 3.0, 4.0):
        elog.append("lease.renewed", "T9", {"at": at, "holder": "late"})
    second = C.apply(
        EventLog(tmp_path), older_than_s=-1e12, now=NOW
    )  # ... made second, named first
    assert second["archive"] < first["archive"]
    with pytest.raises(RuntimeError, match="newest archive first"):
        C.restore(EventLog(tmp_path), tmp_path / first["archive"])
    C.restore(EventLog(tmp_path), tmp_path / second["archive"])
    C.restore(EventLog(tmp_path), tmp_path / first["archive"])


def test_an_archive_header_without_its_after_map_is_refused(tmp_path):
    import json as _json

    log = _log(tmp_path, 1500, 3)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    arch = tmp_path / out["archive"]
    rows = arch.read_text().splitlines()
    head = _json.loads(rows[0])
    del head["after"]
    arch.write_text("\n".join([_json.dumps(head), *rows[1:]]) + "\n")
    with pytest.raises(RuntimeError, match="after"):
        C.restore(EventLog(tmp_path), arch)


def test_an_unreadable_archive_is_a_clean_refusal(tmp_path):
    missing = tmp_path / "missing-archive.jsonl"
    try:
        C.restore(EventLog(tmp_path), missing)
    except RuntimeError as exc:
        assert "cannot read compaction archive" in str(exc)
    else:
        raise AssertionError(
            "a missing archive must be a clean refusal, not a raw filesystem error"
        )


def test_restore_can_resume_after_a_partial_shard_write(tmp_path, monkeypatch):
    log = _log(tmp_path, 1200, 2)
    before = _shards(tmp_path)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    archive = tmp_path / out["archive"]
    real_write = C.fsio.atomic_write
    calls = {"n": 0}

    def fail_on_second_shard(path, data):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("one injected second-shard failure")
        real_write(path, data)

    monkeypatch.setattr(C.fsio, "atomic_write", fail_on_second_shard)
    try:
        C.restore(log, archive)
    except OSError:
        pass
    else:
        raise AssertionError("the injected second-shard write did not fail")
    monkeypatch.undo()

    C.restore(log, archive)
    assert _shards(tmp_path) == before


def test_verify_folds_the_actual_rewritten_log(tmp_path, monkeypatch):
    log = _log(tmp_path, 1200, 1)
    before = _shards(tmp_path)
    real_rewrites = C._rewrites

    def omit_emitted_summaries(*args):
        entries, rewritten = real_rewrites(*args)
        for shard, lines in rewritten.items():
            rewritten[shard] = [raw for raw in lines if "compacted" in raw]
        return entries, rewritten

    monkeypatch.setattr(C, "_rewrites", omit_emitted_summaries)
    try:
        assert not C.report(log, older_than_s=-1e12, now=NOW)["lease_state_equal"]
        try:
            C.apply(log, older_than_s=-1e12, now=NOW)
        except RuntimeError:
            pass
        else:
            raise AssertionError("apply accepted rewrites that omitted every emitted summary")
    finally:
        monkeypatch.undo()

    out = C.apply(log, older_than_s=-1e12, now=NOW)
    assert out["dropped"] > 0
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert _shards(tmp_path) == before


def test_an_unreadable_archive_header_is_not_an_absent_archive(tmp_path, monkeypatch):
    log = _log(tmp_path, 2500, 2)
    cut = {"ts": sorted(e.ts for e in log.read_all() if e.kind == "lease.renewed")[750]}
    monkeypatch.setattr(C, "_iso_cutoff", lambda *_args: cut["ts"])
    first = C.apply(log, now=NOW)
    assert first["dropped"] > 0
    cut["ts"] = "9999"
    second = C.apply(log, now=NOW + 1.0)
    assert second["dropped"] > 0
    newer = tmp_path / second["archive"]
    newer.write_bytes(b"{")
    for operation in (
        lambda: C._unrestored_after(tmp_path / first["archive"]),
        lambda: C._next_seq(newer.parent),
    ):
        try:
            operation()
        except RuntimeError as exc:
            assert "sequence" in str(exc)
        else:
            raise AssertionError("an unreadable archive header was treated as no later archive")


def test_a_present_but_invalid_header_seq_is_refused(tmp_path):
    log = _log(tmp_path, 2500, 2)
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    archive = tmp_path / out["archive"]
    lines = archive.read_text(encoding="utf-8").splitlines(keepends=True)
    good = json.loads(lines[0])
    assert C._header_seq(archive) == good["seq"]
    for header in (
        {**good, "seq": -1},
        {**good, "seq": 1.5},
        {**good, "seq": True},
        {**good, "seq": "x"},
        {**good, "seq": None},
        {**good, "kind": "other"},
        {k: v for k, v in good.items() if k != "after"},
    ):
        archive.write_text(json.dumps(header) + "\n" + "".join(lines[1:]), encoding="utf-8")
        try:
            C._header_seq(archive)
        except RuntimeError as exc:
            assert "sequence" in str(exc)
        else:
            raise AssertionError(f"header {header!r} was accepted")


def test_compacted_log_reader_deduplicates_shard_copies(tmp_path):
    log = _log(tmp_path, 20, 1)
    acquisition = next(event for event in log.read_all() if event.kind == "lease.acquired")
    shard = log.shards()[0]
    (shard.parent / "late-copy.jsonl").write_text(acquisition.to_json() + "\n")
    before = _shards(tmp_path)

    assert C.report(log, older_than_s=-1e12, now=NOW)["lease_state_equal"] is True
    out = C.apply(log, older_than_s=-1e12, now=NOW)
    assert out["dropped"] > 0
    C.restore(EventLog(tmp_path), tmp_path / out["archive"])
    assert _shards(tmp_path) == before


def test_apply_reads_current_shards_inside_the_log_transaction(tmp_path, monkeypatch):
    log = _log(tmp_path, 20, 1)
    shards = list(log.shards())
    assert len(shards) == 1
    shard = shards[0]
    original_bytes = shard.read_bytes()
    real_transaction = log.transaction
    real_reader = C._shard_lines
    waiting = threading.Event()
    proceed = threading.Event()
    locked = threading.Event()
    seen_during_lock = []

    def reader(current_log):
        if current_log is log:
            seen_during_lock.append(locked.is_set())
        return real_reader(current_log)

    monkeypatch.setattr(C, "_shard_lines", reader)

    result = []

    def compact_waiting_caller():
        try:
            result.append(C.apply(log, older_than_s=-1e12, now=NOW))
        except Exception as exc:  # preserve the thread's failure rather than hiding it
            result.append(exc)

    @contextlib.contextmanager
    def before_lock():
        waiting.set()
        assert proceed.wait(timeout=5), "the test never released apply"
        with real_transaction():
            locked.set()
            yield

    monkeypatch.setattr(log, "transaction", before_lock)
    worker = threading.Thread(target=compact_waiting_caller)
    worker.start()
    try:
        assert waiting.wait(timeout=5), "apply never approached its transaction"
        C.apply(EventLog(tmp_path), older_than_s=-1e12, now=NOW)
        remainder = len(original_bytes) - len(shard.read_bytes())
        assert remainder > 0, "the interleaved compaction did not shrink the shard"
        recent = list(log.read_all())[-1]

        def padding_event(text):
            return C.Event(
                "opaque",
                "interleaved-pad-7db9",
                {"note": text},
                recent.agent,
                recent.lamport + 1,
                recent.ts,
                "",
                recent.schema,
            )

        padding = remainder - len(C._encode([padding_event("").to_json()]).encode("utf-8"))
        assert padding >= 0, "the balancing append needs a smaller event representation"
        event = padding_event("x" * padding)
        with EventLog(tmp_path).transaction():
            lines = real_reader(EventLog(tmp_path))
            C.fsio.atomic_write(shard, C._encode([*lines[shard.name], event.to_json()]))
        assert len(shard.read_bytes()) == len(original_bytes), (
            "the append did not restore the original size"
        )
    finally:
        proceed.set()
        worker.join(timeout=5)
    assert not worker.is_alive(), "apply stayed blocked after the test released it"
    if isinstance(result[0], Exception):
        raise result[0]
    assert seen_during_lock == [True], seen_during_lock
    assert result[0] == {"dropped": 0, "summaries": 0, "archive": ""}, result
    assert len(list((tmp_path / C.ARCHIVE_DIR).glob("*.jsonl"))) == 1
    assert "interleaved-pad-7db9" in shard.read_text()
