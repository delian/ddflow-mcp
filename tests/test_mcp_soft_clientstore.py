"""SU-announce: the persisted observation store (`.ddflow/local/mcp-clients.json`).

Two silent notifications in DIFFERENT sessions (shim processes) must accumulate, so the
`unknown -> ignores` transition can fire; a later re-fetch overrides; a bad file never crashes
and never grows without bound; the file holds names, versions and counters only.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ddflow.mcpshim import announce as A
from ddflow.mcpshim import clientstore as CS

INFO = {"name": "a-client-nobody-has-heard-of", "version": "1.0"}


def store(tmp_path, **kw):
    return CS.FileStore(tmp_path / "mcp-clients.json", **kw)


def test_two_silent_sessions_across_two_store_loads_make_it_ignoring(tmp_path):
    A.Observations(store(tmp_path), silent_sessions=2).silent(INFO, "session-1")
    again = A.Observations(store(tmp_path), silent_sessions=2)  # a new process, a new load
    assert again.state(INFO) is None, "one silent session is not enough"
    again.silent(INFO, "session-2")
    assert A.Observations(store(tmp_path), silent_sessions=2).state(INFO) == "ignores"


def test_the_same_session_twice_is_still_one(tmp_path):
    for _ in range(3):
        A.Observations(store(tmp_path), silent_sessions=2).silent(INFO, "session-1")
    assert A.Observations(store(tmp_path), silent_sessions=2).state(INFO) is None


def test_a_later_refetch_overrides_ignores_across_loads(tmp_path):
    for s in ("s1", "s2"):
        A.Observations(store(tmp_path), silent_sessions=2).silent(INFO, s)
    assert A.Observations(store(tmp_path)).state(INFO) == "ignores"
    A.Observations(store(tmp_path)).refetched(INFO)
    assert A.Observations(store(tmp_path)).state(INFO) == "honours"


def test_the_version_is_part_of_the_key(tmp_path):
    for s in ("s1", "s2"):
        A.Observations(store(tmp_path), silent_sessions=2).silent(INFO, s)
    newer = {"name": INFO["name"], "version": "2.0"}
    assert A.Observations(store(tmp_path)).state(INFO) == "ignores"
    assert A.Observations(store(tmp_path)).state(newer) is None, "a new version is learned afresh"


def test_a_probe_is_stored_but_never_a_verdict(tmp_path):
    A.Observations(store(tmp_path)).probe_silent(INFO)
    o = A.Observations(store(tmp_path))
    assert o.state(INFO) is None and o.raw(INFO)["state"] == A.PROBE_SILENT


def test_the_file_holds_names_versions_and_counters_only(tmp_path):
    A.Observations(store(tmp_path), silent_sessions=2).silent(
        {"name": INFO["name"], "version": "1.0", "title": "My Secret Title"}, "abc123"
    )
    text = (tmp_path / "mcp-clients.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert "Secret" not in text
    (row,) = data["rows"].values()
    assert set(row) <= {"state", "basis", "sessions", "day"}
    assert row["sessions"] == ["abc123"]


def test_a_corrupt_file_is_ignored_and_healed_by_the_next_write(tmp_path):
    p = tmp_path / "mcp-clients.json"
    p.write_text("{not json", encoding="utf-8")
    o = A.Observations(CS.FileStore(p))
    assert o.state(INFO) is None
    o.refetched(INFO)
    assert A.Observations(CS.FileStore(p)).state(INFO) == "honours"


def test_a_file_of_the_wrong_shape_is_ignored(tmp_path):
    p = tmp_path / "mcp-clients.json"
    for bad in ("[]", '{"rows": 3}', '{"rows": {"k": 5, "j": {"state": "evil"}}}', "null"):
        p.write_text(bad, encoding="utf-8")
        assert A.Observations(CS.FileStore(p)).state(INFO) is None
        assert len(CS.FileStore(p)) == 0


def test_an_oversized_file_is_ignored_not_read(tmp_path):
    p = tmp_path / "mcp-clients.json"
    A.Observations(CS.FileStore(p)).refetched(INFO)  # a perfectly good row ...
    assert A.Observations(CS.FileStore(p)).state(INFO) == "honours"
    s = CS.FileStore(p, max_bytes=50)  # ... that the cap makes unreadable
    assert len(s) == 0 and A.Observations(s).state(INFO) is None


def test_an_unwritable_location_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    s = CS.FileStore(blocker / "sub" / "mcp-clients.json")  # a parent that is a file
    A.Observations(s).refetched(INFO)  # must not raise
    assert A.Observations(s).state(INFO) is None


def test_the_row_cap_drops_the_oldest(tmp_path):
    day = [100]
    s = store(tmp_path, max_rows=3, today=lambda: day[0])
    for i in range(5):
        day[0] += 1
        s[f"c{i}"] = {"state": "honours", "basis": "observed", "sessions": []}
    assert sorted(s) == ["c2", "c3", "c4"]


def test_the_age_cap_drops_rows_that_have_not_been_seen(tmp_path):
    day = [100]
    s = store(tmp_path, max_age_days=10, today=lambda: day[0])
    s["old"] = {"state": "honours", "basis": "observed", "sessions": []}
    day[0] = 200
    s["new"] = {"state": "ignores", "basis": "observed", "sessions": []}
    assert sorted(s) == ["new"]


def test_sessions_per_row_and_their_length_are_bounded(tmp_path):
    s = store(tmp_path)
    s["k"] = {"state": None, "sessions": [f"{i:040d}" for i in range(500)]}
    row = s["k"]
    assert len(row["sessions"]) <= CS.MAX_SESSIONS and all(len(x) <= 16 for x in row["sessions"])


def test_the_key_is_bounded_and_printable(tmp_path):
    s = store(tmp_path)
    key = A.Observations.key({"name": "n" * 500 + "\x00\n", "version": "v" * 500})
    s[key] = {"state": "honours", "basis": "observed", "sessions": []}
    (k,) = list(s)
    assert len(k) <= 200 and k.isprintable()


def test_the_file_is_replaced_atomically_with_no_litter(tmp_path):
    A.Observations(store(tmp_path)).refetched(INFO)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp-clients.json"]


def test_concurrent_sessions_do_not_lose_each_others_observations(tmp_path):
    import threading

    errors = []

    def one(i):
        try:
            A.Observations(store(tmp_path), silent_sessions=20).silent(INFO, f"s{i:02d}")
        except Exception as exc:  # the test names what broke
            errors.append(exc)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    row = A.Observations(store(tmp_path)).raw(INFO)
    assert sorted(row["sessions"]) == [f"s{i:02d}" for i in range(12)], "a lost update"
    assert [p.name for p in tmp_path.iterdir()] == ["mcp-clients.json"], "the lock is released"


def test_a_lock_left_by_a_crashed_writer_is_cleared_after_a_day(tmp_path):
    lock = tmp_path / "mcp-clients.json.lock"
    lock.mkdir()
    old = time.time() - 3 * 86400
    os.utime(lock, (old, old))
    A.Observations(store(tmp_path)).refetched(INFO)
    assert A.Observations(store(tmp_path)).state(INFO) == "honours"
    assert not lock.exists(), "cleared, taken, then released"


def test_a_busy_lock_costs_a_bounded_wait_and_is_never_removed(tmp_path, monkeypatch):
    lock = tmp_path / "mcp-clients.json.lock"
    lock.mkdir()  # a live writer's lock: fresh
    monkeypatch.setattr(CS, "LOCK_TRIES", 2)
    A.Observations(store(tmp_path)).refetched(INFO)  # writes without the lock
    assert A.Observations(store(tmp_path)).state(INFO) == "honours"
    assert lock.exists(), "a live holder's lock is not robbed or removed by a waiter"


def test_a_recent_lock_is_not_stale_and_the_wait_is_bounded(tmp_path, monkeypatch):
    lock = tmp_path / "mcp-clients.json.lock"
    lock.mkdir()
    hour = time.time() - 3600
    os.utime(lock, (hour, hour))  # an hour old: a slow holder, not a crashed one
    monkeypatch.setattr(CS, "LOCK_TRIES", 5)
    monkeypatch.setattr(CS, "LOCK_WAIT_S", 0.01)
    began = time.monotonic()
    A.Observations(store(tmp_path)).refetched(INFO)
    assert time.monotonic() - began < 2.0, "the wait is LOCK_TRIES * LOCK_WAIT_S, not more"
    assert lock.exists(), "an hour-old lock is left alone"


def test_the_store_keeps_the_standard_mapping_update(tmp_path):
    s = store(tmp_path)
    s.update({"k": {"state": "honours", "basis": "observed", "sessions": []}})
    assert list(s) == ["k"]


# -- end to end: two shim processes ------------------------------------------------------------


def test_two_shim_sessions_that_stay_silent_make_the_client_ignoring(tmp_path):
    from test_mcp_soft_announce import Conn  # the raw client of the announce tests

    lim = {"observe_timeout_s": 0.3, "observe_silent_sessions": 2}
    for n in range(2):
        c = Conn(tmp_path, limits=lim)
        try:
            c.send("ping")
            c.reply(c.n)
            c.hello(INFO["name"], INFO["version"])
            c.send("x/y")
            c.reply(c.n)
            c.swap(f"{n}" * 64)
            c.notes(1.0)  # past the window, no tools/list: silent
        finally:
            c.close()
    third = Conn(tmp_path, limits=lim)
    try:
        third.hello(INFO["name"], INFO["version"])
        third.send("x/y")
        third.reply(third.n)
        res = third.swap("9" * 64)
        assert res["announce"]["capability"] == "ignores"
        assert res["announce"]["announced"] is False and res["announce"]["verdict"] == "hard"
    finally:
        third.close()


def test_announce_store_has_no_clock_environment_or_print():
    src = (Path(CS.__file__)).read_text(encoding="utf-8")
    for banned in ("time.sleep", "time.time", "time.monotonic", "print(", "import os", "tempfile"):
        assert banned not in src, banned
    assert sys and os and time  # (the test module itself may use them)
