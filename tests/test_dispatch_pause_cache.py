"""Bounded pause caches, reservations and dispatch attempt regressions."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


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


def test_idle_delay_validation_accepts_cache_friendly_intervals():
    from ddflow.config_sections.dispatch import _idle_delay

    assert all(_idle_delay(value) == "" for value in (1, 240, 269, 3600, 86400))
    assert all(_idle_delay(value) for value in (True, 0, -1, 270, 1800, 3599, 86401, 1.5, "240"))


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


@pytest.mark.parametrize("pause", [True, False, None])
def test_cold_read_oserror_becomes_blocked(repo, monkeypatch, pause):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    before = dispatch(repo, agent="controller", mode="plan", briefs=False)
    assert any(a["verb"] == "refill" and a["item"] == "READY" for a in before.data["actions"])

    def unreadable(_log, _mark):
        raise OSError("shard missing while hashing")

    original = dispatch_api._make_pause_proof
    monkeypatch.setattr(dispatch_api, "_make_pause_proof", unreadable)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False, pause=pause)

    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["starts"] == []
    assert "two bounded rebuild attempts" in result.reason
    (wait,) = result.data["actions"]
    assert wait["verb"] == "wait" and wait["blocker"]["kind"] == "cold_dispatch_proof"
    assert wait["retry_after_s"] == result.data["next_in_s"]
    assert wait["next_call"]["mcp"]["arguments"]["plan"] is True
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()
    assert not [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"]
    assert not [a for a in result.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]

    cursor = result.data["fingerprint"]
    _assert_repeated_cold_wait_is_unchanged(repo, pause, cursor)

    if pause is None:
        monkeypatch.setattr(dispatch_api, "_make_pause_proof", original)
        recovered = dispatch(repo, agent="controller", mode="tick", briefs=False, since=cursor)
        assert recovered.exit == 0 and recovered.data["unchanged"] is False
        assert recovered.data["fingerprint"] != cursor
        assert any(
            a["verb"] == "refill" and a["item"] == "READY" for a in recovered.data["actions"]
        )


def _assert_repeated_cold_wait_is_unchanged(repo, pause, cursor):
    again = dispatch(repo, agent="controller", mode="tick", briefs=False, pause=pause, since=cursor)
    assert again.exit == 2 and again.data["state"] == "blocked"
    assert again.data["fingerprint"] == cursor
    assert again.data["unchanged"] is True and again.data["actions"] == []
    assert not [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.acted"]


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
    index = dispatch_api._index_dir(repo)
    assert not list(index.glob("*/*.json"))
    assert not (index / "ready.json").exists()


@pytest.mark.parametrize("pause", [None, False])
def test_warm_shard_mark_read_failure_blocks_tick_and_resume(repo, monkeypatch, pause):
    from ddflow.api import dispatch_pause as pause_api

    run_cli(repo, "init")
    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    # Warm the cache with authoritative evidence that contains the pause event.
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    real_mark = pause_api._shard_mark
    real_append_only = pause_api._append_only_forward
    failed = False

    def append_only_then_unreadable(before, log):
        nonlocal failed
        forward = real_append_only(before, log)
        failed = failed or forward
        return forward

    def mark(log):
        if failed:
            raise PermissionError("shard clock became unreadable after prefix validation")
        return real_mark(log)

    monkeypatch.setattr(pause_api, "_append_only_forward", append_only_then_unreadable)
    monkeypatch.setattr(pause_api, "_shard_mark", mark)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False, pause=pause)

    assert failed
    assert result.exit == 2 and result.data["state"] == "blocked"
    (wait,) = result.data["actions"]
    assert wait["blocker"]["kind"] == "cold_dispatch_proof"
    assert wait["next_call"]["mcp"]["arguments"]["plan"] is True
    pauses = [e.data["paused"] for e in EventLog(repo).read_all() if e.kind == "dispatch.paused"]
    assert pauses == [True]


@pytest.mark.parametrize("pending_owner", ["", "remote", "unobservable-local"])
def test_tick_without_kernel_identity_uses_no_unverifiable_reservation(
    repo, monkeypatch, pending_owner
):
    from dataclasses import asdict

    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    proposed = dispatch(repo, agent="controller", briefs=False).data
    fingerprint = proposed["fingerprint"]
    pending, done = dispatch_api._tick_paths(repo, fingerprint)
    if pending_owner:
        owner = asdict(dispatch_api._resident(EventLog(repo, "other-controller")))
        if pending_owner == "remote":
            owner["host"] = "other-host"
        dispatch_api.FS.atomic_write(
            pending,
            json.dumps({"reservation_id": "unknown-foreign", "reservation": owner}),
        )
        original = pending.read_bytes()
    if pending_owner != "unobservable-local":
        monkeypatch.setattr(dispatch_api.PO, "boot_id", lambda: "")
        monkeypatch.setattr(dispatch_api.PO, "pid_namespace", lambda: "")
    monkeypatch.setattr(dispatch_api.PO, "proc_start", lambda _pid: "")

    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    audits = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]

    if pending_owner:
        assert result.exit == 2 and result.data["state"] == "blocked"
        assert pending.read_bytes() == original and not done.exists()
        assert not audits
    else:
        assert result.exit == 0 and result.data["fingerprint"] == fingerprint
        assert any(a["verb"] == "refill" and a["item"] == "READY" for a in result.data["actions"])
        assert done.exists() and not pending.exists()
        assert len(audits) == 1 and audits[0].data["fingerprint"] == fingerprint
        assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
        assert [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"] == audits


def test_unreserved_tick_rechecks_for_a_concurrent_audit(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    plan = dispatch(repo, agent="controller", briefs=False).data
    monkeypatch.setattr(dispatch_api.PO, "pid_namespace", lambda: "")
    decide_then_append = EventLog.decide_then_append
    concurrent = None

    @contextmanager
    def audit_after_preflight(log, decide, *args, **kwargs):
        nonlocal concurrent
        if concurrent is None:
            concurrent = EventLog(repo, "other-controller").append(
                "dispatch.acted",
                "dispatch",
                {
                    "fingerprint": plan["fingerprint"],
                    "tick_id": plan["tick_id"],
                    "controller": "other-controller",
                    "state": plan["state"],
                    "actions": len(plan["actions"]),
                },
            )
        with decide_then_append(log, decide, *args, **kwargs) as result:
            yield result

    monkeypatch.setattr(EventLog, "decide_then_append", audit_after_preflight)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 0 and result.data["fingerprint"] == plan["fingerprint"]
    audits = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert concurrent is not None and audits == [concurrent]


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
    # Recovery of the first fingerprint is intentionally ahead of this decision callback.
    fresh = "0" * 24 if stream["fingerprint"] != "0" * 24 else "1" * 24
    stream.update(fingerprint=fresh, tick_id=f"tick:{fresh}")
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
    audits = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert len(audits) == 2
    for fingerprint in {first.data["fingerprint"], fresh}:
        assert sum(event.data["fingerprint"] == fingerprint for event in audits) == 1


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
