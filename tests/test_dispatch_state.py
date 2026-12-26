"""Dispatch cursor, reservation, marker and cold-index regressions."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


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
    now = time.time()  # one instant: the fingerprint names the lease window (B03dca7936a)
    first = dispatch(repo, agent="controller", mode="tick", briefs=False, now=now)
    assert first.exit == 0, first.reason
    assert first.data["schema"] == "dispatch@2"

    again = dispatch(repo, agent="controller", mode="tick", briefs=False, now=now)
    assert [a["id"] for a in again.data["actions"]] == [a["id"] for a in first.data["actions"]]
    cursor = dispatch(
        repo,
        agent="controller",
        briefs=False,
        since=first.data["fingerprint"],
        now=now,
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

    result = dispatch_api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 0
    fingerprint = result.data["fingerprint"]
    log = EventLog(repo, "controller")
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    material = json.loads(done.read_text(encoding="utf-8"))
    prove_audit = dispatch_api._audit_is_proven
    assert dispatch_api._done_tick(log, done, fingerprint, prove_audit) == "done"

    material["fingerprint"] = bad_value
    done.write_text(json.dumps(material), encoding="utf-8")

    assert prove_audit(log, fingerprint, material["audit"])
    assert dispatch_api._done_tick(log, done, fingerprint, prove_audit) is None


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
                if args[0] == done or args[0].name == "paused.json"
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

    # Keep a valid warm completion for A, but exercise a genuinely new tick B:
    # A's authoritative history is allowed to recover before the decision callback.
    stream = {**stream, "fingerprint": "b" * 24, "tick_id": f"tick:{'b' * 24}"}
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
    assert len(audits) == 2
    for expected in {fingerprint, stream["fingerprint"]}:
        assert sum(ev.data["fingerprint"] == expected for ev in audits) == 1, (
            f"expected exactly one authoritative audit for {expected}"
        )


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
    calls = []

    def checked(log, stream, done, pending=None):
        fingerprint = stream["fingerprint"]
        assert fingerprint in acted_fingerprints(log.read_all()), (
            "done marker finalized before authoritative audit arrived"
        )
        calls.append(fingerprint)
        return original(log, stream, done, pending)

    monkeypatch.setattr(dispatch_api, "_complete_marker", checked)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 0
    assert len([e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]) == 1
    assert calls == [result.data["fingerprint"]]
    _pending, done = dispatch_api._tick_paths(repo, calls[0])
    assert json.loads(done.read_text())["fingerprint"] == calls[0]
