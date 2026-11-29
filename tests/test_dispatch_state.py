"""Dispatch cursor, reservation, marker and cold-index regressions."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


def test_malformed_pause_after_cursor_is_not_unchanged(repo):
    first = dispatch(repo, agent="controller", mode="plan", briefs=False)
    fingerprint = first.data["fingerprint"]
    EventLog(repo, "controller").append("dispatch.paused", "dispatch", {"paused": None})

    result = dispatch(repo, agent="controller", mode="plan", briefs=False, since=fingerprint)

    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["unchanged"] is False
    assert result.data["starts"] == []
    assert not [a for a in result.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]


def test_pause_between_projection_and_audit_never_emits_stale_refill(repo, monkeypatch):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    real_stream = api._stream
    injected = [False]

    def interleaved(read):
        projected = real_stream(read)
        if not injected[0]:
            injected[0] = True
            read.log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "other"})
        return projected

    monkeypatch.setattr(api, "_stream", interleaved)
    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 0
    assert result.data["state"] == "paused"
    assert result.data["starts"] == []
    assert result.data["moves"] == []
    assert result.data["chains"]["chains"] == []
    assert not [a for a in result.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]
    audits = [ev for ev in EventLog(repo, "controller").read_all() if ev.kind == "dispatch.acted"]
    assert len(audits) == 1
    assert audits[0].data["fingerprint"] == result.data["fingerprint"]


def test_contended_pause_refresh_is_outside_append_transaction(repo, monkeypatch):
    from copy import copy

    from ddflow.api import dispatch as api
    from ddflow.services.dispatch import actions as ACT

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    captured = []
    real_audit = api._audit_tick

    def capture(read, stream):
        captured.append(copy(read))
        return real_audit(read, stream)

    monkeypatch.setattr(api, "_audit_tick", capture)
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0 and len(captured) == 1
    monkeypatch.setattr(api, "_audit_tick", real_audit)
    read = captured[0]
    read.events = list(read.events)
    fingerprint = first.data["fingerprint"]
    stream = dict(first.data)
    depth = [0]
    callback_depths = []
    stream_depths = []
    actual_tx = read.log.transaction
    actual_read_all = read.log.read_all
    actual_decide = read.log.decide_then_append
    actual_stream = api._stream

    @contextmanager
    def observed_tx():
        with actual_tx():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

    def checked_read_all(*args, **kwargs):
        assert depth[0] == 0, "complete event replay ran inside the append transaction"
        return actual_read_all(*args, **kwargs)

    def checked_stream(current_read):
        stream_depths.append(depth[0])
        assert depth[0] == 0, "stream reconstruction ran inside the append transaction"
        return actual_stream(current_read)

    def contending_decide(decide):
        read.log._fold_retry_budget = lambda: 0

        def racing_decide():
            call = len(callback_depths) + 1
            callback_depths.append(depth[0])
            if call == 1:
                result = decide()
                read.log.append("session.note", "contention", {"text": "force locked fallback"})
                return result
            if call == 2:
                assert depth[0] == 1, "the pause must arrive in the locked fallback"
                read.log.append(
                    "dispatch.paused", "dispatch", {"paused": True, "controller": "other"}
                )
            return decide()

        return actual_decide(racing_decide)

    monkeypatch.setattr(read.log, "transaction", observed_tx)
    monkeypatch.setattr(read.log, "read_all", checked_read_all)
    monkeypatch.setattr(read.log, "decide_then_append", contending_decide)
    monkeypatch.setattr(api, "_stream", checked_stream)

    assert api._audit_tick(read, stream) is True
    assert stream["state"] == "paused"
    assert ACT.is_paused(read.events) is True
    assert callback_depths == [0, 1, 0]
    assert all(value == 0 for value in stream_depths)
    assert not [a for a in stream["actions"] if a["verb"] in {"recover", "resume", "refill"}]
    assert read.rows == []
    assert read.move_rows == []
    assert read.lane_plan["chains"] == []
    audits = [event for event in read.log.read_all() if event.kind == "dispatch.acted"]
    assert sum(event.data.get("fingerprint") == fingerprint for event in audits) == 1
    assert audits[-1].data["fingerprint"] == stream["fingerprint"]


def test_restored_stale_done_marker_is_reconciled(repo):
    from ddflow.api import dispatch as api
    from ddflow.core.events import Event

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0
    fingerprint = first.data["fingerprint"]
    _pending, done = api._tick_paths(repo, fingerprint)
    assert done.exists()
    log = EventLog(repo, "controller")
    preserved = []
    for line in log.shard.read_text(encoding="utf-8").splitlines():
        snapshot_line = line
        event = json.loads(line)
        if event["kind"] == "dispatch.acted":
            event["kind"] = "session.note"
            encoded = json.dumps(event, separators=(",", ":"))
            # A note's free-form subject preserves the byte length without changing
            # the acted payload retained by this synthetic crash-recovery fixture.
            event["subject"] += "x" * (len(line) - len(encoded))
            encoded = json.dumps(event, separators=(",", ":"))
            event["id"] = Event.from_json(encoded).compute_id()
            snapshot_line = json.dumps(event, separators=(",", ":"))
            assert len(snapshot_line) == len(line)
            assert Event.from_json(snapshot_line).compute_id() == event["id"]
        preserved.append(snapshot_line)
    log.shard.write_text("\n".join(preserved) + "\n", encoding="utf-8")
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]

    rebuilt = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert rebuilt.exit == 0
    audits = [
        ev
        for ev in log.read_all()
        if ev.kind == "dispatch.acted" and ev.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1
    assert audits[0].data["tick_id"] == rebuilt.data["tick_id"]
    assert done.exists()
    repeated = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert repeated.data["tick_id"] == rebuilt.data["tick_id"]
    assert len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"]) == 1


def test_missing_projection_cannot_mask_durable_pause_validate(repo):
    first = dispatch(repo, agent="controller", mode="plan", briefs=False)
    fingerprint = first.data["fingerprint"]
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False})
    unchanged = dispatch(repo, agent="controller", mode="plan", briefs=False, since=fingerprint)
    assert unchanged.exit == 0
    assert unchanged.data["unchanged"] is True
    assert unchanged.data["actions"] == []

    log.append("dispatch.paused", "dispatch", {"paused": None})
    unavailable = dispatch(repo, agent="controller", mode="plan", briefs=False, since=fingerprint)
    assert unavailable.exit == 2
    assert unavailable.data["state"] == "blocked"
    assert unavailable.data["unchanged"] is False
    assert not [
        a for a in unavailable.data["actions"] if a["verb"] in {"recover", "resume", "refill"}
    ]


def test_since_is_a_read_only_unchanged_cursor_and_tick_writes_once(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    first = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0, first.reason
    assert first.data["schema"] == "dispatch@2"

    again = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert [a["id"] for a in again.data["actions"]] == [a["id"] for a in first.data["actions"]]
    cursor = dispatch(
        repo,
        agent="controller",
        briefs=False,
        since=first.data["fingerprint"],
    )
    assert cursor.data["unchanged"] is True
    assert cursor.data["actions"] == []
    assert cursor.data["fingerprint"] == first.data["fingerprint"]
    acted = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == first.data["fingerprint"]
    assert acted[0].data["actions"] == len(first.data["actions"])


def test_marker_reservation_and_finalization_are_serialized(repo, monkeypatch):
    from pathlib import Path

    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    pending, done = api._tick_paths(repo, "f" * 24)
    stream = {"fingerprint": "f" * 24, "tick_id": "tick:" + "f" * 24}
    original_tx = log.transaction
    original_write = api.FS.atomic_write
    original_unlink = Path.unlink
    held = [0]
    unlinked = []

    @contextmanager
    def observed_tx():
        with original_tx():
            held[0] += 1
            try:
                yield log
            finally:
                held[0] -= 1

    def guarded_write(path, text, **kwargs):
        if Path(path) in {pending, done}:
            assert held[0], f"marker write escaped append lock: {path.name}"
        return original_write(path, text, **kwargs)

    def guarded_unlink(path, *args, **kwargs):
        if Path(path) in {pending, done}:
            assert held[0], f"marker unlink escaped append lock: {path.name}"
            unlinked.append(Path(path))
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(log, "transaction", observed_tx)
    monkeypatch.setattr(api.FS, "atomic_write", guarded_write)
    monkeypatch.setattr(Path, "unlink", guarded_unlink)

    assert api._begin_tick(log, stream) == "reserve"
    assert pending.exists() and not done.exists()
    with log.transaction():
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": stream["fingerprint"],
                "tick_id": stream["tick_id"],
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    assert api._complete_marker(log, stream, done, pending) is True
    assert done.exists() and not pending.exists()
    assert unlinked == [pending]
    assert held[0] == 0


def test_reservation_identity_uses_entropy_port(repo, monkeypatch):
    from ddflow.api import dispatch as api

    monkeypatch.setattr(
        api.ENTROPY.DEFAULT, "uuid4", lambda: "01234567-89ab-cdef-0123-456789abcdef"
    )
    fingerprint = "d" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    pending, _done = api._tick_paths(repo, fingerprint)

    assert api._begin_tick(EventLog(repo, "controller"), stream) == "reserve"
    assert api.FS.read_json(pending)["reservation_id"] == "0123456789abcdef0123456789abcdef"


def test_finalization_preserves_replaced_reservation(repo):
    from ddflow.api import dispatch as api

    fingerprint = "a" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    pending, done = api._tick_paths(repo, fingerprint)
    assert api._begin_tick(EventLog(repo, "controller"), stream) == "reserve"
    newer = api.FS.read_json(pending)
    newer["reservation_id"] = "newer-reserver"
    api.FS.atomic_write(pending, json.dumps(newer))
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    assert api._complete_marker(log, stream, done, pending) is False
    assert api.FS.read_json(pending)["reservation_id"] == "newer-reserver"
    assert not done.exists(), "mismatched reservation must not publish a completion marker"
    assert api._begin_tick(log, stream) == "done"
    assert len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"]) == 1


def test_done_plus_pending_crash_binds_exact_reservation(repo, monkeypatch):
    from ddflow.api import dispatch as api

    planned = dispatch(repo, agent="controller", mode="plan", briefs=False)
    assert planned.exit == 0
    fingerprint = planned.data["fingerprint"]
    stream = {"fingerprint": fingerprint, "tick_id": planned.data["tick_id"]}
    log = EventLog(repo, "controller")
    pending, done = api._tick_paths(repo, fingerprint)
    assert api._begin_tick(log, stream) == "reserve"
    original_pending = json.dumps(api.FS.read_json(pending))
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )

    real_delete = api._delete_if_same

    def crash_before_cleanup(path, _binding):
        if path == pending:
            raise RuntimeError("injected crash after durable done")
        return real_delete(path, _binding)

    monkeypatch.setattr(api, "_delete_if_same", crash_before_cleanup)
    with pytest.raises(RuntimeError, match="injected crash after durable done"):
        api._complete_marker(log, stream, done, pending)
    assert done.exists() and pending.exists()

    recovered_stream = dict(stream)
    assert api._begin_tick(EventLog(repo, "recovery"), recovered_stream) == "done"
    replacement = api.FS.read_json(pending)
    replacement["reservation_id"] = "different-reservation"
    api.FS.atomic_write(pending, json.dumps(replacement))
    assert (
        api._complete_marker(EventLog(repo, "recovery"), recovered_stream, done, pending) is False
    )
    assert api.FS.read_json(pending)["reservation_id"] == "different-reservation"

    api.FS.atomic_write(pending, original_pending)
    monkeypatch.setattr(api, "_delete_if_same", real_delete)
    retried = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert retried.exit == 0
    assert retried.data["fingerprint"] == fingerprint
    assert done.exists() and not pending.exists()
    assert len([event for event in log.read_all() if event.kind == "dispatch.acted"]) == 1


def test_missing_host_in_reservation_is_unknown(repo):
    from dataclasses import asdict

    from ddflow.api import dispatch as api

    _pending, pending = api._tick_paths(repo, "b" * 24)
    fields = asdict(api._resident(EventLog(repo, "controller")))
    fields.pop("host")
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps({"reservation_id": "t1", "reservation": fields}))
    assert api._pending_process(EventLog(repo, "controller"), pending)[0] == "unknown"


def test_deeply_nested_pending_marker_fails_closed(repo):
    from ddflow.api import dispatch as api

    _pending, done = api._tick_paths(repo, "c" * 24)
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text("[" * 2000 + "]" * 2000)
    assert api._pending_document(done) == (None, None)
    assert api._pending_process(EventLog(repo, "controller"), done)[0] == "unknown"


@pytest.mark.parametrize("marker_name", ["paused", "done"])
def test_deeply_nested_derived_marker_is_rebuilt_or_unavailable(repo, marker_name):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    planned = dispatch(repo, agent="controller", mode="plan", briefs=False)
    if marker_name == "paused":
        log.append("dispatch.paused", "dispatch", {"paused": True})
        marker_path = api._index_dir(repo) / "paused.json"
    else:
        _pending, marker_path = api._tick_paths(repo, planned.data["fingerprint"])
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    if marker_name == "paused":
        assert api._pause_state(log) is None

    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    dangerous = [
        action
        for action in result.data["actions"]
        if action["verb"] in {"recover", "resume", "refill"}
    ]
    assert not dangerous
    assert result.data["starts"] == []
    if marker_name == "paused":
        assert result.exit == 0 and result.data["state"] == "paused"
    else:
        assert result.exit == 2 and result.data["state"] == "blocked"


def test_pending_marker_uses_bounded_nofollow_port(repo, monkeypatch):
    from ddflow.api import dispatch as api

    pending, _done = api._tick_paths(repo, "e" * 24)
    pending.parent.mkdir(parents=True, exist_ok=True)
    actual = api.FS.read_regular_file_nofollow
    calls = []

    def capped(path, *, limit=None):
        calls.append(limit)
        return actual(path, limit=limit)

    monkeypatch.setattr(api.FS, "read_regular_file_nofollow", capped)
    pending.write_bytes(b"{}" + b"x" * api._PENDING_MAX_BYTES)
    assert api._pending_document(pending) == (None, None)
    assert calls == [api._PENDING_MAX_BYTES + 1]

    pending.write_text('{"reservation_id":"resident"}', encoding="utf-8")
    document, version = api._pending_document(pending)
    assert document == {"reservation_id": "resident"}
    assert version == api.DG.content_digest(pending.read_bytes())


@pytest.mark.parametrize("audit", [None, {"id": "not-a-real-event"}])
def test_forged_done_marker_needs_authoritative_audit(repo, audit):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config

    fingerprint = "c" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    done.parent.mkdir(parents=True, exist_ok=True)
    material = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "mark": dispatch_api._shard_mark(log),
    }
    if audit is not None:
        material["audit"] = audit
    done.write_text(json.dumps(material), encoding="utf-8")

    with log.transaction():
        assert dispatch_api._begin_tick_locked(log, stream) is None
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is False
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


@pytest.mark.parametrize("bad_value", [[], {}, {"nested": 1}])
def test_nonscalar_done_fingerprint_fails_closed(repo, bad_value):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config

    fingerprint = "f" * 24
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text(json.dumps({"fingerprint": bad_value, "mark": 8}))
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}", "state": "work"}
    read = SimpleNamespace(
        repo=repo, log=EventLog(repo, "controller"), me="controller", cfg=Config.load(repo)
    )

    assert dispatch_api._audit_tick(read, stream) is False
    assert done.exists()
    assert not [ev for ev in read.log.read_all() if ev.kind == "dispatch.acted"]


@pytest.mark.parametrize("keep_pending", [True, False])
def test_durable_audit_repairs_pending_or_lost_marker(repo, monkeypatch, keep_pending):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.services.dispatch import actions as action_service

    fingerprint = "f" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    log = EventLog(repo, "controller")
    pending, done = dispatch_api._tick_paths(repo, fingerprint)
    assert dispatch_api._begin_tick(log, stream) == "reserve"
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    dispatch_api._write_pause(repo, log, False, "fixture")
    EventLog(repo, "notes").append("session.note", "divider", {"text": "unrelated tail event"})
    if not keep_pending:
        pending.unlink()
    assert not done.exists()

    depth = [0]
    original_tx = EventLog.transaction
    original_history = EventLog.read_all
    original_shard_read = dispatch_api.FS.read_regular_file_nofollow

    @contextmanager
    def observed_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    def bounded_history(self, *args, **kwargs):
        assert not depth[0], "full history parser entered the append transaction"
        return original_history(self, *args, **kwargs)

    def bounded_shard_read(*args, **kwargs):
        if depth[0]:
            # Growing done/pause ledgers use the descriptor-size bound; only small
            # pending reservations retain the fixed byte cap.
            expected_limit = (
                dispatch_api._marker_limit(repo) + 1
                if args[0] == done
                else dispatch_api._PENDING_MAX_BYTES + 1
            )
            assert kwargs["limit"] == expected_limit
        return original_shard_read(*args, **kwargs)

    monkeypatch.setattr(EventLog, "transaction", observed_tx)
    monkeypatch.setattr(EventLog, "read_all", bounded_history)
    monkeypatch.setattr(dispatch_api.FS, "read_regular_file_nofollow", bounded_shard_read)
    assert dispatch_api._begin_tick(log, stream) == "done"
    assert done.exists() and not pending.exists()

    def unnecessary_full_scan(_events):
        raise AssertionError("repaired done marker fell back to full-history discovery")

    monkeypatch.setattr(action_service, "acted_fingerprints", unnecessary_full_scan)
    assert dispatch_api._begin_tick(log, stream) == "done"
    assert len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"]) == 1


def test_missing_audit_cursor_shard_requests_reconstruction(monkeypatch):
    import ddflow.api.dispatch_pause as pause_api

    monkeypatch.setattr(
        pause_api,
        "_shard_mark",
        lambda _log: [("worker.jsonl", 100, 2)],
    )

    def missing(_log, _name):
        raise FileNotFoundError("cursor shard removed")

    monkeypatch.setattr(pause_api, "_shard_file", missing)
    assert (
        pause_api._audit_window(object(), {"shard": "worker.jsonl", "offset": 0, "bytes": 1})
        is None
    )


def test_audit_locator_repairs_legacy_done_and_bounds_warm_reuse(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    fingerprint = "e" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    assert dispatch_api._complete_marker(log, stream, done) is True

    # A legacy marker with the current mark but no locator is reconstructed from
    # authoritative bytes, not accepted because its cache happens to match.
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    current_mark = dispatch_api._shard_mark(log)
    done.write_text(
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "mark": current_mark,
            }
        ),
        encoding="utf-8",
    )
    assert json.loads(done.read_text(encoding="utf-8"))["mark"] == dispatch_api._shard_mark(log)
    assert dispatch_api._begin_tick(log, stream) == "done"

    locator = json.loads(done.read_text(encoding="utf-8"))["audit"]
    assert {"id", "shard", "offset", "bytes", "digest"} <= locator.keys()
    assert locator["offset"] >= 0 and locator["bytes"] > 0
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})

    def forbidden_history(*args, **kwargs):
        raise AssertionError("warm-done proof unexpectedly reparsed history")

    windows = []
    actual_tail = dispatch_api.read_range_nofollow

    def bounded_tail(path, start, window):
        windows.append(window)
        assert 0 < window <= locator["bytes"] + 1
        return actual_tail(path, start, window)

    with monkeypatch.context() as guard:
        for method in ("read_all", "_read_shard", "_read_delta"):
            guard.setattr(EventLog, method, forbidden_history)
        guard.setattr(dispatch_api, "read_range_nofollow", bounded_tail)
        with log.transaction():
            assert dispatch_api._begin_tick_locked(log, stream) == "done"
    assert windows
    audits = [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]
    assert [ev.data["fingerprint"] for ev in audits] == [fingerprint]


def test_warm_done_marker_finalizes_inside_decision_transaction(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    fingerprint = "a" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    with log.transaction():
        dispatch_api._complete_marker(log, stream, done)

    real_decide = log.decide_then_append
    real_complete = dispatch_api._complete_marker
    outer_depth = [0]
    seen_depths = []

    @contextmanager
    def observed_decide(callback):
        with real_decide(callback) as decision:
            outer_depth[0] += 1
            try:
                yield decision
            finally:
                outer_depth[0] -= 1

    def checked_complete(log_, stream_, done_, pending_=None):
        seen_depths.append(outer_depth[0])
        assert outer_depth[0] > 0, "warm-done marker finalization escaped the decision lock"
        return real_complete(log_, stream_, done_, pending_)

    monkeypatch.setattr(log, "decide_then_append", observed_decide)
    monkeypatch.setattr(dispatch_api, "_complete_marker", checked_complete)
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is True
    assert seen_depths == [1]
    assert outer_depth[0] == 0
    audits = [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]
    assert len(audits) == 1, "a warm done tick must reuse the audit, not append another"


def test_lost_done_marker_does_not_duplicate_durable_audit(repo):
    from ddflow.api.dispatch import _tick_paths

    first = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0
    fingerprint = first.data["fingerprint"]
    _pending, done = _tick_paths(repo, fingerprint)
    done.unlink()
    assert not done.exists()

    second = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert second.exit == 0
    assert second.data["fingerprint"] == fingerprint
    assert done.exists()
    acted = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == fingerprint


def test_durable_audit_precedes_done_marker_finalization(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.services.dispatch.actions import acted_fingerprints

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    original = dispatch_api._complete_marker

    def checked(log, stream, done, pending=None):
        fingerprint = stream["fingerprint"]
        assert fingerprint in acted_fingerprints(log.read_all()), (
            "done marker finalized before authoritative audit arrived"
        )
        return original(log, stream, done, pending)

    monkeypatch.setattr(dispatch_api, "_complete_marker", checked)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 0
    assert len([e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]) == 1


def test_pause_cache_reads_only_appended_bytes_under_transaction(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    for index in range(64):
        fingerprint = f"{index:024x}"
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    with log.transaction():
        dispatch_api._write_pause(repo, log, False, "controller")
    original_size = log.shard.stat().st_size
    windows = []
    real_tail = dispatch_api.TAIL.tail_bytes

    def bounded_tail(path, window):
        assert window < original_size, (
            f"read {window} bytes into existing history of {original_size}"
        )
        windows.append(window)
        return real_tail(path, window)

    def cannot_read_history(self, *args, **kwargs):
        raise AssertionError("whole-shard/history read inside the warm writer lock")

    def cached_pause():
        with monkeypatch.context() as guard:
            for method in ("read_all", "_read_shard", "_read_delta"):
                guard.setattr(EventLog, method, cannot_read_history)
            guard.setattr(dispatch_api.TAIL, "tail_bytes", bounded_tail)
            with log.transaction():
                return dispatch_api._pause_state(log)

    fingerprint = "d" * 24
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    assert cached_pause() is False, "unrelated appends preserve the cached false pause"
    first_append_end = log.shard.stat().st_size
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "pauser"})
    assert cached_pause() is True
    final_append_end = log.shard.stat().st_size

    assert windows == [first_append_end - original_size + 1, final_append_end - original_size + 1]


def test_pending_unproved_reservation_returns_unavailable_not_success(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    attempts = [0]

    def cannot_prere(_log, _stream):
        attempts[0] += 1

    monkeypatch.setattr(dispatch_api, "_begin_tick", cannot_prere)
    fingerprint = "d" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }

    result = dispatch_api._audit_tick(read, stream)

    assert result is False
    assert attempts[0] == 2
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


def test_tick_attempts_are_independent_of_resume_hour_budget(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    cfg = Config.load(repo)
    cfg.dispatch.resume_per_lane_h = 3
    cfg.dispatch.tick_attempts = 1
    log = EventLog(repo, "controller")
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=cfg)
    attempts = []

    def cannot_reserve(_log, _stream):
        attempts.append(_stream["tick_id"])

    monkeypatch.setattr(dispatch_api, "_begin_tick", cannot_reserve)
    stream = {
        "fingerprint": "a" * 24,
        "tick_id": "tick:" + "a" * 24,
        "state": "work",
        "actions": [],
    }

    assert dispatch_api._audit_tick(read, stream) is False
    assert attempts == ["tick:" + "a" * 24]
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


def test_tick_attempts_validation_rejects_unbounded_values():
    from ddflow.config_sections.dispatch import _tick_attempts

    assert all(_tick_attempts(value) == "" for value in (1, 2, 8))
    assert all(_tick_attempts(value) for value in (True, 1.5, 0, 9, "2"))


def test_idle_delay_validation_rejects_immediate_rereads():
    from ddflow.config_sections.dispatch import _idle_delay

    assert all(_idle_delay(value) == "" for value in (1, 240, 3600, 86400))
    assert all(_idle_delay(value) for value in (True, 0, -1, 86401, 1.5, "240"))


@pytest.mark.parametrize("entry", ["tick", "pause"])
def test_cold_public_entry_computes_outside_append_lock(repo, monkeypatch, entry):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    _idx = api._index_dir(repo)
    assert not (_idx / "ready.json").exists()
    depth = [0]
    original_tx = EventLog.transaction
    original_history = EventLog.read_all
    original_locations = api._audit_locations
    original_proof = api._make_pause_proof
    original_pause = api._write_pause

    @contextmanager
    def checked_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    def outside(fn):
        def read_only(*args, **kwargs):
            assert depth[0] == 0, "cold reading/hash work ran under the append lock"
            return fn(*args, **kwargs)

        return read_only

    def pause_write(*args, **kwargs):
        assert depth[0] > 0
        return original_pause(*args, **kwargs)

    monkeypatch.setattr(EventLog, "transaction", checked_tx)
    monkeypatch.setattr(EventLog, "read_all", outside(original_history))
    monkeypatch.setattr(api, "_audit_locations", outside(original_locations))
    monkeypatch.setattr(api, "_make_pause_proof", outside(original_proof))
    monkeypatch.setattr(api, "_write_pause", pause_write)

    if entry == "pause":
        result = dispatch(repo, agent="controller", pause=True, briefs=False)
        assert result.data["state"] == "paused"
    else:
        result = dispatch(repo, agent="controller", mode="tick", briefs=False)
        assert result.exit == 0
    assert (_idx / "ready.json").exists() and (_idx / "paused.json").exists()


@pytest.mark.parametrize("pause", [True, False])
def test_cold_read_oserror_becomes_blocked(repo, monkeypatch, pause):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    EventLog(repo, "controller").append("session.note", "seed", {"text": "one event"})

    def unreadable(_log, _mark):
        raise OSError("shard missing while hashing")

    monkeypatch.setattr(dispatch_api, "_make_pause_proof", unreadable)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False, pause=pause)

    assert result.exit == 2
    assert result.data["state"] == "waiting"
    assert result.data["starts"] == []
    assert "two bounded rebuild attempts" in result.reason
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()
    assert not [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"]
    assert not [a for a in result.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]


def test_torn_existing_audit_cannot_publish_ready_or_duplicate(repo):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    fingerprint = "a" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    with log.shard.open("ab") as stream:
        stream.write(b"not-json\n")

    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["starts"] == []
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"][1:]
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    assert not done.exists()
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()


def test_done_write_failure_preserves_reservation_and_single_audit(repo, monkeypatch):
    from ddflow.api import dispatch as api

    fingerprint = "b" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}", "state": "work"}
    log = EventLog(repo, "controller")
    pending, done = api._tick_paths(repo, fingerprint)
    assert api._begin_tick(log, stream) == "reserve"
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    original_write = api.FS.atomic_write

    def fail_done(path, content, **kwargs):
        if path == done:
            raise OSError("injected crash before durable completion")
        return original_write(path, content, **kwargs)

    monkeypatch.setattr(api.FS, "atomic_write", fail_done)
    with pytest.raises(OSError, match="injected crash"):
        api._complete_marker(log, stream, done, pending)
    assert pending.exists() and not done.exists()

    monkeypatch.setattr(api.FS, "atomic_write", original_write)
    assert api._begin_tick(log, stream) == "done"
    assert done.exists()
    assert len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"]) == 1


def test_contended_tick_never_hashes_prefix_inside_append_transaction(repo, monkeypatch):
    from ddflow.api import dispatch as api
    from ddflow.config import Config

    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0
    log = EventLog(repo, "controller")
    stream = {key: first.data[key] for key in ("fingerprint", "tick_id", "state", "actions")}
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    depth = [0]
    callback_depths = []
    actual_tx = log.transaction
    actual_decide = log.decide_then_append
    actual_digest = api.FS.digest_regular_file_nofollow

    @contextmanager
    def observed_tx():
        with actual_tx():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

    def checked_digest(*args, **kwargs):
        assert depth[0] == 0, "whole-prefix pause proof ran inside the append transaction"
        return actual_digest(*args, **kwargs)

    moved = [False]

    def contending_decide(decide):
        def raced_decide():
            callback_depths.append(depth[0])
            if not moved[0]:
                moved[0] = True
                EventLog(repo, "other").append(
                    "session.note", "contention", {"text": "publish a concurrent tail"}
                )
            return decide()

        return actual_decide(raced_decide)

    monkeypatch.setattr(log, "transaction", observed_tx)
    monkeypatch.setattr(log, "_fold_retry_budget", lambda: 0)
    monkeypatch.setattr(log, "decide_then_append", contending_decide)
    monkeypatch.setattr(api.FS, "digest_regular_file_nofollow", checked_digest)

    assert api._audit_tick(read, stream) is True
    assert callback_depths == [0, 1]
    assert depth[0] == 0
    assert len([event for event in log.read_all() if event.kind == "dispatch.acted"]) == 1


def test_locked_retry_never_runs_full_audit_recovery(repo, monkeypatch):
    from copy import copy

    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    captured = []
    real_stream = api._stream

    def capture(read):
        captured.append(copy(read))
        return real_stream(read)

    monkeypatch.setattr(api, "_stream", capture)
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0 and len(captured) == 1
    monkeypatch.setattr(api, "_stream", real_stream)
    read = captured[0]
    read.events = list(read.events)
    fingerprint = "a" * 24
    stream = {**first.data, "fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    depth = [0]
    callback_depths = []
    audit_reconstruction_depths = []
    moved = [False]
    actual_tx = read.log.transaction
    actual_read_all = read.log.read_all
    actual_decide = read.log.decide_then_append
    actual_audit_locations = api._audit_locations

    @contextmanager
    def observed_tx():
        with actual_tx():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

    def checked_read_all(*args, **kwargs):
        assert depth[0] == 0, "full log replay ran inside the append transaction"
        return actual_read_all(*args, **kwargs)

    def checked_audit_locations(*args, **kwargs):
        assert depth[0] == 0, "audit reconstruction ran inside the append transaction"
        audit_reconstruction_depths.append(depth[0])
        return actual_audit_locations(*args, **kwargs)

    def contending_decide(decide):
        read.log._fold_retry_budget = lambda: 0

        def racing_decide():
            callback_depths.append(depth[0])
            result = decide()
            if not moved[0]:
                moved[0] = True
                read.log.append("session.note", "contention", {"text": "force locked retry"})
            return result

        return actual_decide(racing_decide)

    monkeypatch.setattr(read.log, "transaction", observed_tx)
    monkeypatch.setattr(read.log, "read_all", checked_read_all)
    monkeypatch.setattr(read.log, "decide_then_append", contending_decide)
    monkeypatch.setattr(api, "_audit_locations", checked_audit_locations)

    assert api._audit_tick(read, stream) is True
    assert callback_depths == [0, 1]
    assert audit_reconstruction_depths
    assert all(value == 0 for value in audit_reconstruction_depths)
    assert depth[0] == 0
    _pending, done = api._tick_paths(repo, fingerprint)
    assert done.exists() and not _pending.exists()
    audits = [
        event
        for event in read.log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1


def test_pause_failure_does_not_invent_pending_reservation(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    EventLog(repo, "controller").append(
        "dispatch.paused", "dispatch", {"paused": "not-a-boolean", "controller": "other"}
    )

    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    code, out, err = run_cli(repo, "dispatch", "--tick", "--agent", "controller", "--json")

    assert result.exit == 2 and result.data["state"] == "blocked"
    assert not [
        action
        for action in result.data["actions"]
        if action["verb"] in {"recover", "resume", "refill"}
    ]
    assert all(
        not action["id"].startswith("wait:reservation:") for action in result.data["actions"]
    )
    assert result.data["starts"] == [] and result.data["moves"] == []
    assert code == 2
    assert "cold dispatch proof" in f"{out}\n{err}"
    assert "pending tick reservation" not in f"{out}\n{err}"


def test_rejected_pause_change_leaves_checkpoint_consistent(repo):
    import ddflow.api.dispatch_pause as pause_api
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    assert api._rebuild_index(log) is False
    checkpoint = {"paused": False, "mark": [], "current_mark": [], "proof": {}, "transition": None}
    stream = {"_pause_checkpoint": checkpoint, "fingerprint": "a" * 24}

    def rejected_begin(*_args):
        raise AssertionError("stale pause projection reached reservation")

    tools = {"newer_pause": lambda *_: True, "begin_locked": rejected_begin}
    result = pause_api._bounded_tick_attempt(
        SimpleNamespace(repo=repo, log=log), stream, False, "reserve", tools
    )

    assert result is None
    assert stream["_pause_checkpoint"] is checkpoint
    assert checkpoint["paused"] is False


def test_audit_eligibility_uses_authoritative_log_fallback(repo):
    from ddflow.api.dispatch import _requires_audit

    read = SimpleNamespace(
        events=None, log=EventLog(repo, "controller"), mode="plan", monitor_dirty=False
    )
    read.log.append("dispatch.paused", "dispatch", {"paused": None})
    assert _requires_audit(read, {"unchanged": False}) is True
    valid_read = SimpleNamespace(
        events=None,
        log=EventLog(repo / "empty", "controller"),
        mode="plan",
        monitor_dirty=False,
    )
    assert _requires_audit(valid_read, {"unchanged": False}) is False


def test_contended_rebuild_refuses_full_locked_scan(repo, monkeypatch):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    log.append("session.note", "seed", {"text": "one valid historical event"})
    depth = [0]
    calls = [0]
    violations = []
    original_tx = EventLog.transaction
    original_history = EventLog.read_all
    original_proof = api._make_pause_proof

    @contextmanager
    def measured_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    def moving_marks(event_log):
        calls[0] += 1
        name = event_log.shard.name
        return [[name, event_log.shard.stat().st_size, calls[0]]]

    def history_outside(*args, **kwargs):
        if depth[0]:
            violations.append("history")
        return original_history(*args, **kwargs)

    def proof_outside(*args, **kwargs):
        if depth[0]:
            violations.append("proof")
        return original_proof(*args, **kwargs)

    import ddflow.api.dispatch_pause as pause_api

    monkeypatch.setattr(EventLog, "transaction", measured_tx)
    monkeypatch.setattr(EventLog, "read_all", history_outside)
    monkeypatch.setattr(pause_api, "_shard_mark", moving_marks)
    monkeypatch.setattr(api, "_make_pause_proof", proof_outside)
    before = [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]
    idx = api._index_dir(repo)
    idx.mkdir(parents=True, exist_ok=True)
    (idx / "ready.json").write_text('{"schema":"dispatch-index@1"}')
    (idx / "paused.json").write_text(json.dumps({"paused": False, "proof": {}}))
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["starts"] == []
    assert not [a for a in result.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]
    assert [ev for ev in log.read_all() if ev.kind == "dispatch.acted"] == before
    assert api.FS.read_json(idx / "paused.json") == {"paused": False, "proof": {}}
    assert violations == []


def test_cold_rebuild_reads_outside_lock_and_publishes_inside(repo, monkeypatch):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    depth = [0]
    calls = []
    original_tx = EventLog.transaction
    original_history = EventLog.read_all
    original_locations = api._audit_locations
    original_proof = api._make_pause_proof
    original_pause = api._write_pause

    @contextmanager
    def checked_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    def measured(name, fn):
        def checked(*args, **kwargs):
            if name == "pause_write":
                assert depth[0] > 0
            else:
                assert depth[0] == 0
            calls.append(name)
            return fn(*args, **kwargs)

        return checked

    monkeypatch.setattr(EventLog, "transaction", checked_tx)
    monkeypatch.setattr(EventLog, "read_all", measured("history", original_history))
    monkeypatch.setattr(api, "_audit_locations", measured("audit_locations", original_locations))
    monkeypatch.setattr(api, "_make_pause_proof", measured("proof", original_proof))
    monkeypatch.setattr(api, "_write_pause", measured("pause_write", original_pause))

    assert api._rebuild_index(log) is False
    assert calls == ["history", "audit_locations", "proof", "pause_write"]
    assert (api._index_dir(repo) / "ready.json").exists()


def test_cold_rebuild_cannot_resume_away_a_concurrent_pause(repo, monkeypatch):

    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()
    log = EventLog(repo, "controller")
    real_mark = log.mark
    done = threading.Event()
    errors = []
    contended = [False]

    def pause():
        try:
            result = dispatch(repo, agent="pauser", pause=True, briefs=False)
            if result.exit != 0:
                errors.append(f"pause exit={result.exit}: {result!r}")
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            done.set()

    writer = threading.Thread(target=pause, daemon=True)

    def contend_after_history(*args, **kwargs):
        if not contended[0]:
            contended[0] = True
            writer.start()
            # With an atomic rebuild the writer may be blocked here; without it the
            # pause event can land before this mark although the snapshot was older.
            done.wait(timeout=1.0)
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(log, "mark", contend_after_history)
    dispatch_api._rebuild_index(log)
    writer.join(timeout=5)
    assert not writer.is_alive(), f"pause writer did not finish: {errors}"
    assert errors == [], errors
    assert contended[0]
    assert dispatch_api._pause_state(log) is True
    checkpoint = dispatch(repo, agent="controller", briefs=False)
    assert checkpoint.data["state"] == "paused"
    assert checkpoint.data["starts"] == []
    assert not [a for a in checkpoint.data["actions"] if a["verb"] in {"refill", "resume"}]

    def pause_events():
        return [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"]

    assert len(pause_events()) == 1, "fixture failed to install the concurrent pause"
    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.exit == 0
    assert [ev.data.get("paused") for ev in pause_events()] == [True, False]


def test_tick_finalization_cannot_overwrite_a_later_pause(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    inserted = [False]
    original = dispatch_api._complete_marker

    def pause_before_final_marker(log, stream, done, pending=None):
        # Drive the second controller between the audit append and final pause-cache write.
        # Its real pause event must survive finalization, whether true concurrently or nested.
        if not inserted[0]:
            inserted[0] = True
            assert dispatch(repo, agent="pauser", pause=True, briefs=False).exit == 0
        return original(log, stream, done, pending)

    monkeypatch.setattr(dispatch_api, "_complete_marker", pause_before_final_marker)
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert dispatch_api._pause_state(EventLog(repo, "controller")) is True

    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.exit == 0
    values = [
        ev.data.get("paused") for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"
    ]
    assert values == [True, False]


@pytest.mark.parametrize("before", [None, {}, [[]], [["shard", 1]]])
def test_newer_pause_flag_rejects_malformed_marks(before):
    from ddflow.api.dispatch_pause import _newer_pause_flag

    assert _newer_pause_flag(SimpleNamespace(), before, True) is None


def test_newer_pause_flag_reconstructs_after_unreadable_mark(monkeypatch):
    import ddflow.api.dispatch_pause as pause_api

    def unreadable(_log):
        raise OSError("shard unreadable")

    monkeypatch.setattr(pause_api, "_shard_mark", unreadable)
    assert pause_api._newer_pause_flag(SimpleNamespace(), [["shard", 1, 0]], True) is None


def test_unreadable_appended_shard_requires_repair(repo, monkeypatch):
    import ddflow.api.dispatch_pause as pause_api

    def unreadable(_path, _window):
        raise FileNotFoundError("marked shard disappeared")

    monkeypatch.setattr(pause_api.TAIL, "tail_bytes", unreadable)
    assert pause_api._appended_events(repo / "shard", 1, 10) is None


def test_markers_reject_larger_history_with_rewound_lamport(repo):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    fingerprint = "c" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    for item in (fingerprint, "b" * 24):
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": item,
                "tick_id": f"tick:{item}",
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    dispatch_api._complete_marker(log, stream, done)
    dispatch_api._write_pause(repo, log, False, "controller")

    before = json.loads(done.read_text(encoding="utf-8"))
    cached_pause = json.loads(
        (dispatch_api._index_dir(repo) / "paused.json").read_text(encoding="utf-8")
    )
    real_highs = [shard[2] for shard in before["mark"]]
    assert real_highs and all(0 < high == real_highs[0] for high in real_highs)
    assert [shard[2] for shard in cached_pause["mark"]] == real_highs
    original_size = log.shard.stat().st_size
    restored = json.loads(log.shard.read_text(encoding="utf-8").splitlines()[-1])
    restored["kind"] = "dispatch.paused"
    restored["lamport"] = max(0, real_highs[0] - 1)
    restored["data"] = {"paused": True, "controller": "controller", "note": "x" * 4096}
    log.shard.write_text(json.dumps(restored) + "\n", encoding="utf-8")
    assert log.shard.stat().st_size > original_size
    assert dispatch_api._append_only_forward(before["mark"], log) is False
    assert dispatch_api._append_only_forward(cached_pause["mark"], log) is False

    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is False
    assert [ev for ev in log.read_all() if ev.kind == "dispatch.acted"] == []
    paused_path = dispatch_api._index_dir(repo) / "paused.json"
    assert json.loads(paused_path.read_text(encoding="utf-8"))["paused"] is True
    # Neither falsely acknowledge a completed tick nor replay work whose outcome is
    # unknown after a history restore. Unknown is explicit unavailability, with no audit.
    assert dispatch_api._audit_tick(read, stream) is False
    assert [ev for ev in log.read_all() if ev.kind == "dispatch.acted"] == []


def test_same_process_tick_audits_are_serialized(monkeypatch):
    from ddflow.api import dispatch as dispatch_api

    first_entered = threading.Event()
    second_entered = threading.Event()
    release = threading.Event()
    counter_lock = threading.Lock()
    active = [0]

    def fake_audit(_read, stream):
        with counter_lock:
            active[0] += 1
            assert active[0] == 1
        entered = first_entered if stream["id"] == 1 else second_entered
        entered.set()
        assert release.wait(5)
        with counter_lock:
            active[0] -= 1
        return True

    monkeypatch.setattr(dispatch_api, "_audit_tick_inner", fake_audit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(dispatch_api._audit_tick, None, {"id": 1})
        assert first_entered.wait(5)
        second = pool.submit(dispatch_api._audit_tick, None, {"id": 2})
        assert not second_entered.wait(0.2)
        release.set()
        assert first.result(timeout=10) is True
        assert second.result(timeout=10) is True
    assert active[0] == 0


def test_two_concurrent_ticks_collapse_to_one_acted_event(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(
            pool.map(
                lambda _n: dispatch(repo, agent="controller", mode="tick", briefs=False),
                range(2),
            )
        )

    assert all(row.exit == 0 for row in rows)
    assert len({row.data["fingerprint"] for row in rows}) == 1
    assert len([e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]) == 1
