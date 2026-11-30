"""Pause/resume ordering and bounded cache regressions for dispatch."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


def test_warm_tick_and_pause_use_bounded_index_under_lock(repo, monkeypatch):
    from ddflow.api.dispatch import _index_dir

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert (_index_dir(repo) / "ready.json").exists()

    depth = [0]
    entered = [0]
    original_tx = EventLog.transaction

    @contextmanager
    def observed_tx(self):
        with original_tx(self):
            entered[0] += 1
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    original_read = EventLog.read_all

    def no_history_scan(self, *args, **kwargs):
        assert not depth[0], "a full history read happened inside the log transaction"
        return original_read(self, *args, **kwargs)

    from ddflow.api import dispatch as dispatch_api
    from ddflow.api import dispatch_pause as pause_api
    from ddflow.infra import fsio as proof_fs

    digests = []
    actual_digest = proof_fs.digest_regular_file_nofollow

    def checked_digest(*args, **kwargs):
        assert not depth[0], "a full prefix digest happened inside the append transaction"
        digests.append((depth[0], args[0]))
        return actual_digest(*args, **kwargs)

    monkeypatch.setattr(proof_fs, "digest_regular_file_nofollow", checked_digest)
    calls = []
    original_audit = dispatch_api._audit_tick

    def observed_audit(read, stream):
        calls.append(stream["fingerprint"])
        return original_audit(read, stream)

    original_verified = pause_api._verified_pause_checkpoint

    def successful_checkpoint(*args, **kwargs):
        checkpoint = original_verified(*args, **kwargs)
        assert checkpoint is not None, "warm checkpoint preparation rejected valid evidence"
        return checkpoint

    monkeypatch.setattr(EventLog, "transaction", observed_tx)
    monkeypatch.setattr(EventLog, "read_all", no_history_scan)
    monkeypatch.setattr(dispatch_api, "_audit_tick", observed_audit)
    monkeypatch.setattr(dispatch_api, "_verified_pause_checkpoint", successful_checkpoint)
    monkeypatch.setattr(pause_api, "_verified_pause_checkpoint", successful_checkpoint)
    before_pause = len(digests)
    assert dispatch(repo, agent="controller", pause=True, briefs=False).data["state"] == "paused"
    assert dispatch_api._pause_state(EventLog(repo, "controller")) is True
    diagnostic_calls = len(digests)
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.data["state"] == "work"
    assert entered[0] > 0
    assert len(calls) == 1
    # Validating saved and advanced prefixes happens outside the append lock;
    # bound this fixture's proof work explicitly rather than losing the measurement.
    assert before_pause < len(digests) <= before_pause + 13
    assert diagnostic_calls < len(digests) <= diagnostic_calls + 8
    assert all(depth == 0 for depth, _path in digests)


def test_foreign_live_pending_tick_is_never_stolen(repo, sleeper, monkeypatch):
    from dataclasses import asdict

    import ddflow.api.dispatch as api
    from ddflow.config import Config
    from ddflow.infra import fsio as FS
    from ddflow.services.dispatch.actions import ACTOR

    fingerprint = "b" * 24
    pending, done = api._tick_paths(repo, fingerprint)
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "unchanged": False,
        "state": "work",
        "actions": [
            {
                "verb": "refill",
                "mode": "auto",
                "state": "actionable",
                "lane": "controller",
                "item": "READY",
                "owner": "controller",
                "deadline_at": 1,
                "attempt_budget": 1,
                "next_call": {"cli": "ddflow claim READY"},
            }
        ],
        "actions_total": 1,
        "actions_omitted": 0,
        "peers": [],
        "actor": dict(ACTOR),
        "caps": {},
        "next_in_s": 270,
        "next_check_s": 270,
    }
    owner = sleeper("tick-reserver")
    FS.atomic_write(
        pending,
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": stream["tick_id"],
                "reservation_id": "foreign-reserver-resume-incident",
                "reservation": asdict(owner),
            }
        ),
    )
    read = SimpleNamespace(
        log=EventLog(repo, "controller"),
        cfg=Config.load(repo),
        repo=repo,
        mode="tick",
        briefs=False,
        me="controller",
        rows=[],
        move_rows=[],
        lane_plan={"chains": []},
        events=EventLog(repo).read_all(),
        free=0,
        parallel=SimpleNamespace(limit=1),
        monitor_dirty=False,
    )
    monkeypatch.setattr(api, "_stream", lambda _read: dict(stream))
    blocked = api._dispatch_result(read, "")
    assert blocked.exit == 2
    assert blocked.data["state"] == "blocked"
    assert len(blocked.data["actions"]) == 1
    waiter = blocked.data["actions"][0]
    _assert_pending_wait(read, owner, blocked, waiter)
    assert pending.exists() and not done.exists()
    assert not [e for e in read.log.read_all() if e.kind == "dispatch.acted"]

    blocked_fingerprint = blocked.data["fingerprint"]
    assert blocked_fingerprint != stream["fingerprint"]
    assert blocked_fingerprint != ""

    os.kill(owner.pid, 9)
    time.sleep(0.3)
    finished = api._dispatch_result(read, blocked_fingerprint)
    assert finished.exit == 0
    assert finished.data["unchanged"] is False
    assert finished.data["fingerprint"] == stream["fingerprint"]
    assert any(a["item"] == "READY" for a in finished.data["actions"])
    assert len([e for e in read.log.read_all() if e.kind == "dispatch.acted"]) == 1


def _assert_pending_wait(read, owner, blocked, waiter):
    mode = read.cfg.dispatch.act.get("wait") or "auto"
    assert waiter["verb"] == "wait" and waiter["mode"] == mode
    expected_state = (
        "operator_unavailable"
        if read.cfg.dispatch.actions_max == 0
        else "waiting_operator"
        if mode == "ask"
        else "wait"
    )
    assert waiter["state"] == expected_state
    assert waiter["owner"] == (
        "operator" if mode != "auto" or read.cfg.dispatch.actions_max == 0 else read.me
    )
    assert waiter["attempt_budget"] == int(mode != "off" and read.cfg.dispatch.actions_max != 0)
    assert waiter["retry_after_s"] == read.cfg.dispatch.next_check_s
    assert blocked.data["actions_total"] == 2
    assert blocked.data["actions_omitted"] == 1
    assert waiter["evidence"][0]["reserver"]["pid"] == owner.pid
    assert waiter["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert waiter["next_call"]["mcp"]["arguments"]["view"] == "owners"


def test_live_foreign_audit_rebuilds_done_without_replay(repo, sleeper):
    from dataclasses import asdict

    from ddflow.api import dispatch as api

    fingerprint = "f" * 24
    owner = sleeper("tick-reserver")
    pending, done = api._tick_paths(repo, fingerprint)
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    api.FS.atomic_write(
        pending,
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": stream["tick_id"],
                "reservation_id": "foreign-reservation",
                "reservation": asdict(owner),
            }
        ),
    )
    foreign = EventLog(repo, "worker-foreign")
    foreign.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "tick-reserver",
            "state": "work",
            "actions": 0,
        },
    )
    pending_state, _ = api._pending_process(EventLog(repo, "controller"), pending)
    assert pending_state not in {"ours", "dead"}
    assert not done.exists()

    assert api._begin_tick(EventLog(repo, "controller"), stream) == "done"
    assert done.exists()
    assert not pending.exists()
    assert len([ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.acted"]) == 1


def test_live_foreign_reservation_without_audit_stays_reserved(repo, sleeper):
    from dataclasses import asdict

    from ddflow.api import dispatch as api

    fingerprint = "e" * 24
    owner = sleeper("tick-reserver")
    pending, done = api._tick_paths(repo, fingerprint)
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    api.FS.atomic_write(
        pending,
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": stream["tick_id"],
                "reservation_id": "foreign-reservation",
                "reservation": asdict(owner),
            }
        ),
    )
    pending_state, _ = api._pending_process(EventLog(repo, "controller"), pending)
    assert pending_state not in {"ours", "dead"}

    assert api._begin_tick(EventLog(repo, "controller"), stream) is None
    assert pending.exists()
    assert not done.exists()
    assert not [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.acted"]


def test_stale_cleanup_never_deletes_a_newer_reservation(repo, monkeypatch):
    from dataclasses import asdict

    import ddflow.api.dispatch as api
    from ddflow.infra import fsio as FS
    from ddflow.infra import procowner as PO

    fingerprint = "c" * 24
    pending, done = api._tick_paths(repo, fingerprint)
    stale = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "reservation_id": "old-reservation",
        "reservation": asdict(api._resident(EventLog(repo, "controller"))),
    }
    stale["reservation"]["pid"] += 10
    FS.atomic_write(pending, json.dumps(stale))
    monkeypatch.setattr(PO, "verdict", lambda _rec, _here: ("dead", "known-dead fixture"))
    stream = {"fingerprint": fingerprint, "tick_id": stale["tick_id"]}
    original_delete = api._delete_if_same

    def replaced_while_deleting(path, digest):
        destination = pending
        if path == destination:
            FS.atomic_write(
                destination,
                json.dumps({**stale, "reservation_id": "fresh-live-reservation"}),
            )
        return original_delete(path, digest)

    monkeypatch.setattr(api, "_delete_if_same", replaced_while_deleting)
    assert api._begin_tick(EventLog(repo, "controller"), stream) is None
    assert FS.read_json(pending)["reservation_id"] == "fresh-live-reservation"
    assert not done.exists()

    pending.unlink()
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
    api._complete_marker(log, stream, done, pending)  # another actor already removed it
    assert done.exists()


def test_tick_fingerprint_cannot_escape_index_directory(repo):
    from ddflow.api.dispatch import _tick_paths

    with pytest.raises(ValueError, match="invalid dispatch fingerprint"):
        _tick_paths(repo, "../escape")


def test_append_forward_requires_lamport_not_just_bytes():
    from ddflow.api.dispatch import _append_only_forward

    log = SimpleNamespace(mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 101, 8)]))
    before = [("worker.jsonl", 100, 9)]
    assert _append_only_forward(before, log) is False
    lag = SimpleNamespace(mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 100, 8)]))
    assert _append_only_forward(before, lag) is False
    forward = SimpleNamespace(
        mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 104, 10)])
    )
    assert _append_only_forward([("worker.jsonl", 100, 9)], forward) is True
    regressed = SimpleNamespace(
        mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 101, 7)])
    )
    assert _append_only_forward([("worker.jsonl", 100, 9)], regressed) is False


@pytest.mark.parametrize("bad", ["true", None])
def test_nonboolean_pause_payload_fails_closed(tmp_path, bad):
    from ddflow.api.dispatch_pause import _newer_pause_flag

    path = tmp_path / "malformed.jsonl"
    record = {"kind": "dispatch.paused", "subject": "dispatch", "data": {"paused": bad}}
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    log = SimpleNamespace(
        mark=lambda **_kwargs: SimpleNamespace(shards=[(path.name, path.stat().st_size, 1)]),
        shards=lambda: [path],
    )
    with pytest.raises(ValueError, match=r"malformed dispatch.paused"):
        _newer_pause_flag(log, [(path.name, 0, 0)], False)


def _build_large_markers(repo):
    import ddflow.api.dispatch_pause as pause_api
    from ddflow.api import dispatch as api

    for index in range(192):
        EventLog(repo, f"actor-{index:02d}").append("session.note", "fixture", {"text": "history"})
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "controller"})
    api._write_pause(repo, log, True, "controller")
    paused_path = api._index_dir(repo) / "paused.json"
    assert paused_path.stat().st_size > api._PENDING_MAX_BYTES
    assert pause_api._pause_state(log) is True

    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    planned = api.dispatch(repo, agent="controller", mode="plan", briefs=False)
    assert planned.exit == 0
    fingerprint = planned.data["fingerprint"]
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": planned.data["tick_id"],
            "controller": "controller",
            "state": planned.data["state"],
            "actions": len(planned.data["actions"]),
        },
    )
    assert api._rebuild_index(log) is False
    _pending, done = api._tick_paths(repo, fingerprint)
    assert done.exists() and done.stat().st_size > api._PENDING_MAX_BYTES
    return log, fingerprint, paused_path, done


def _expunge_audits_preserving_history(log):
    from ddflow.core.events import Event

    restored = []
    for line in log.shard.read_text(encoding="utf-8").splitlines(keepends=True):
        event = json.loads(line)
        if event["kind"] != "dispatch.acted":
            restored.append(line)
            continue
        event["kind"] = "session.note"
        suffix = "\n" if line.endswith("\n") else ""
        encoded = json.dumps(event, separators=(",", ":"))
        padding = len(line) - len(suffix) - len(encoded)
        assert padding >= 0
        event["subject"] += "x" * padding
        encoded = json.dumps(event, separators=(",", ":"))
        event["id"] = Event.from_json(encoded).compute_id()
        snapshot_line = json.dumps(event, separators=(",", ":")) + suffix
        assert len(snapshot_line) == len(line)
        assert Event.from_json(snapshot_line).compute_id() == event["id"]
        restored.append(snapshot_line)
    log.shard.write_text("".join(restored), encoding="utf-8")


def test_growing_derived_markers_keep_valid_pause_and_done_evidence(repo):
    from ddflow.api import dispatch as api

    log, fingerprint, _paused_path, done = _build_large_markers(repo)
    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 0
    assert result.data["fingerprint"] == fingerprint
    audits = [
        event
        for event in log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1 and done.exists()


def test_large_stale_done_is_quarantined_then_audited_once(repo):
    from ddflow.api import dispatch as api

    log, fingerprint, _paused_path, done = _build_large_markers(repo)
    assert done.stat().st_size > api._PENDING_MAX_BYTES
    _expunge_audits_preserving_history(log)

    assert api._rebuild_index(log, fingerprint=fingerprint) is False
    assert not done.exists()

    retried = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert retried.exit == 0
    assert retried.data["fingerprint"] == fingerprint
    assert (
        len(
            [
                event
                for event in log.read_all()
                if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
            ]
        )
        == 1
    )


def test_marker_budget_failure_preserves_previous_pause(repo, monkeypatch):
    from ddflow.api import dispatch as api

    log, fingerprint, paused_path, _done = _build_large_markers(repo)
    before_pause = paused_path.read_bytes()
    assert run_cli(repo, "config", "dispatch.derived_marker_max_bytes", "4096")[0] == 0
    attempted_writes = []
    actual_write = api.FS.atomic_write

    def guarded_write(path, data, *, exclusive=False):
        attempted_writes.append(path)
        return actual_write(path, data, exclusive=exclusive)

    monkeypatch.setattr(api.FS, "atomic_write", guarded_write)

    assert api._rebuild_index(log, fingerprint=fingerprint) is None
    assert not attempted_writes
    assert paused_path.read_bytes() == before_pause


def test_bounded_json_matches_json_dumps_at_byte_limit():
    from ddflow.api import dispatch as api

    record = {"fingerprint": "a" * 24, "mark": []}
    expected = json.dumps(record, sort_keys=True)
    assert (
        api.FS.encode_json_bounded(record, limit=len(expected.encode()), sort_keys=True) == expected
    )
    assert api.FS.encode_json_bounded({"padding": "x" * 128}, limit=16) is None
    assert api.FS.encode_json_bounded(record, limit=1) is None


def test_pause_setting_recurses_no_cold_proof_inside_transaction(repo, monkeypatch):
    import ddflow.api.dispatch_pause as pause_api
    from ddflow.api import dispatch as api
    from ddflow.config import Config
    from ddflow.services.dispatch import actions as ACT

    log = EventLog(repo, "controller")
    log.append("session.note", "fixture", {"text": "initial"})
    api._write_pause(repo, log, False, "controller")
    actual_tx = log.transaction
    actual_digest = api.FS.digest_regular_file_nofollow
    depth = [0]
    moved = [False]

    @contextmanager
    def contended_tx():
        if not moved[0]:
            moved[0] = True
            log.append("session.note", "other", {"text": "force tail recheck"})
        with actual_tx():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

    def checked_digest(*args, **kwargs):
        assert depth[0] == 0, "pause validation hashed a prefix while holding its writer lock"
        return actual_digest(*args, **kwargs)

    monkeypatch.setattr(log, "transaction", contended_tx)
    monkeypatch.setattr(api.FS, "digest_regular_file_nofollow", checked_digest)

    api._set_pause(log, Config.load(repo), None, "controller", True)

    assert ACT.is_paused(log.read_all()) is True
    assert pause_api._pause_state(log) is True
    assert depth[0] == 0


@pytest.mark.parametrize(
    ("wait_mode", "max_actions", "expected_mode", "expected_state", "expected_budget"),
    [
        ("auto", 8, "auto", "wait", 1),
        ("ask", 8, "ask", "waiting_operator", 1),
        ("off", 8, "off", "wait", 0),
        ("auto", 0, "ask", "operator_unavailable", 0),
    ],
)
def test_wait_modes_and_budget_preserve_bounded_inspection(
    repo, wait_mode, max_actions, expected_mode, expected_state, expected_budget
):
    from ddflow.api import dispatch as api
    from ddflow.config import Config

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    planned = dispatch(repo, agent="controller", mode="plan", briefs=False)
    fingerprint = planned.data["fingerprint"]
    stream = {"fingerprint": fingerprint, "tick_id": planned.data["tick_id"]}
    assert api._begin_tick(EventLog(repo, "other-session"), stream) == "reserve"
    run_cli(repo, "config", "dispatch.act.wait", wait_mode)
    run_cli(repo, "config", "dispatch.actions_max", str(max_actions))
    read = SimpleNamespace(repo=repo, me="controller", cfg=Config.load(repo))

    action = api._pending_wait_action(read, stream)

    assert action["mode"] == expected_mode
    assert action["state"] == expected_state
    assert action["attempt_budget"] == expected_budget
    assert action["blocker"]["kind"] == "pending_reservation"
    assert action["blocker"]["reserver"]["session"] == "other-session"
    assert action["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert action["next_call"]["mcp"]["arguments"]["view"] == "owners"
    assert wait_mode == "off" or action["next_call"]["cli"] in action["question"]
    if max_actions == 0:
        assert "no automatic action budget remains" in action["why"]
    if wait_mode == "off":
        assert "automatic wait and scheduled retries are disabled" in action["why"]
        assert "question" not in action
        assert "retry_after_s" not in action
        blocked = dispatch(repo, agent="controller", mode="tick", briefs=False)
        assert blocked.exit == 2
        assert blocked.data["actions"][0]["mode"] == "off"
        _pending, _done = api._tick_paths(repo, fingerprint)
        assert _pending.exists()


def test_rebuild_returns_valid_unpaused_boolean_not_unavailability(repo):
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    log.append("session.note", "fixture", {"text": "unrelated progress"})

    assert api._rebuild_index(log) is False
    assert api._pause_state(log) is False


@pytest.mark.parametrize("suffix", [b'{"broken"\n', b"\x80bad\n"])
def test_malformed_append_never_reuses_cached_pause(repo, suffix):
    import ddflow.api.dispatch_pause as pause_api
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False})
    api._write_pause(repo, log, False, "fixture")
    assert api._pause_state(log) is False
    shard = log.shard
    with shard.open("ab") as stream:
        stream.write(suffix)

    assert pause_api._appended_events(shard, 0, shard.stat().st_size) is None
    assert api._pause_state(log) is None


@pytest.mark.parametrize("bad", [None, "false", "true"])
@pytest.mark.parametrize("mode", ["plan", "tick"])
def test_malformed_pause_record_is_bounded_unavailable(repo, bad, mode):
    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    assert dispatch(repo, agent="controller", pause=False, briefs=False).exit == 0
    assert (api._index_dir(repo) / "ready.json").exists()
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "fixture"})
    record = json.loads(log.shard.read_text(encoding="utf-8").splitlines()[-1])
    record["data"]["paused"] = bad
    record["id"] = Event.from_json(json.dumps(record)).compute_id()
    with log.shard.open("ab") as stream:
        stream.write(json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n")

    outcome = dispatch(repo, agent="controller", mode=mode, briefs=False)

    assert outcome.exit == 2
    assert outcome.data["state"] == "blocked"
    assert outcome.data["starts"] == []
    assert not [a for a in outcome.data["actions"] if a["verb"] in {"recover", "resume", "refill"}]


def test_resume_after_lost_cache_update_is_reconciled_from_durable_log(repo):
    from ddflow.api.dispatch import _index_dir
    from ddflow.infra import fsio as FS

    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    marker_path = _index_dir(repo) / "paused.json"
    stale = FS.read_json(marker_path)
    assert dispatch(repo, agent="controller", pause=False, briefs=False).exit == 0
    # Restore only the earlier valid checkpoint, as if resume's cache update crashed.
    FS.atomic_write(marker_path, json.dumps(stale))

    result = dispatch(repo, agent="controller", pause=True, briefs=False)

    assert result.exit == 0
    assert [e.data["paused"] for e in EventLog(repo).read_all() if e.kind == "dispatch.paused"] == [
        True,
        False,
        True,
    ]
    assert FS.read_json(marker_path)["paused"] is True


@pytest.mark.parametrize("raw", ["null", "[]", '"string"'])
def test_malformed_done_marker_recovers_from_event_not_marker(repo, raw):
    from ddflow.api.dispatch import _begin_tick, _tick_paths
    from ddflow.infra import fsio as FS

    fingerprint = "a" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}", "state": "work"}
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
    _pending, done = _tick_paths(repo, fingerprint)
    FS.atomic_write(done, raw)

    assert _begin_tick(log, stream) == "done"
    assert len([e for e in log.read_all() if e.kind == "dispatch.acted"]) == 1
    FS.atomic_write(done, json.dumps({"fingerprint": 42, "mark": 8}))
    assert _begin_tick(log, stream) is None


def test_cold_pause_and_resume_keep_log_order(repo, monkeypatch):
    import ddflow.api.dispatch as dispatch_api

    pause_started = threading.Event()
    resume_started = threading.Event()
    original_rebuild = dispatch_api._rebuild_index
    original_tx = EventLog.transaction

    def rebuilt_paused_index(log):
        if threading.current_thread().name == "pause":
            pause_started.set()
            assert resume_started.wait(10), "resume did not reach its locked recheck"
        return original_rebuild(log)

    def ordered_tx(self):
        if threading.current_thread().name == "resume":
            resume_started.set()
        return original_tx(self)

    monkeypatch.setattr(dispatch_api, "_rebuild_index", rebuilt_paused_index)
    monkeypatch.setattr(EventLog, "transaction", ordered_tx)
    outcomes = {}
    errors = {}

    def call(name, paused):
        try:
            outcomes[name] = dispatch(repo, agent="controller", pause=paused, briefs=False)
        except Exception as exc:
            errors[name] = repr(exc)

    first = threading.Thread(target=call, args=("pause", True), name="pause")
    second = threading.Thread(target=call, args=("resume", False), name="resume")
    first.start()
    assert pause_started.wait(10), "cold pause did not reach rebuilding"
    second.start()
    first.join(45)
    second.join(45)
    assert not first.is_alive() and not second.is_alive()
    assert not errors, errors
    assert all(outcome.exit == 0 for outcome in outcomes.values())
    assert dispatch(repo, agent="controller", pause=False, briefs=False).data["state"] != "paused"
    events = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.paused"]
    assert [e.data["paused"] for e in events] == [True, False]


def test_pending_tick_marker_recovers_authoritatively(repo):
    from ddflow.api.dispatch import _audit_tick, _begin_tick, _tick_paths

    fingerprint = "a" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    from ddflow.config import Config

    read = SimpleNamespace(
        log=EventLog(repo, "controller"), cfg=Config.load(repo), repo=repo, me="controller"
    )
    assert _begin_tick(read.log, stream) == "reserve"
    pending, done = _tick_paths(repo, fingerprint)
    assert pending.exists() and not done.exists()

    _audit_tick(read, stream)

    assert not pending.exists() and done.exists()
    acted = [e for e in read.log.read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == fingerprint
    _audit_tick(read, stream)
    assert len([e for e in read.log.read_all() if e.kind == "dispatch.acted"]) == 1


def test_pause_drains_and_resume_reopens_without_native_session_assumption(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    paused = dispatch(repo, agent="controller", briefs=False, pause=True)
    assert paused.data["state"] == "paused"
    assert not [a for a in paused.data["actions"] if a["verb"] in {"refill", "resume"}]
    assert paused.data["starts"] == []
    assert paused.data["chains"]["chains"] == []
    assert not [m for m in paused.data["moves"] if m["verb"] == "RESUME"]
    assert "1. READY" not in paused.data["text"]
    assert paused.data["actions"][-1]["verb"] == "wait"
    assert paused.data["actor"] == {
        "kind": "control_session",
        "native_session_resume": "not_assumed",
        "daemon_scheduling": "not_assumed",
    }
    resumed = dispatch(repo, agent="controller", briefs=False, pause=False)
    assert resumed.data["state"] == "work"
    assert any(a["verb"] == "refill" for a in resumed.data["actions"])


def test_disabled_tick_retains_exact_pending_question(repo, monkeypatch):
    from test_orchestrator_monitor import _committed_paused_worktree, _request_paused_approval

    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    monkeypatch.setenv("DDFLOW_DISPATCH_ENABLED", "false")

    out = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert out.exit == 2
    assert out.data["state"] == "paused"
    assert out.data["starts"] == [] and out.data["chains"]["chains"] == []
    pending = [a for a in out.data["actions"] if a["verb"] == "approve-relay"]
    assert len(pending) == 1
    assert all(pending[0]["approval"][key] for key in ("id", "digest", "expires_at"))
    assert not any(a["verb"] in {"refill", "resume"} for a in out.data["actions"])


def test_pause_drains_all_legacy_projection_kinds(cfg):
    from ddflow.api.dispatch import _apply_drain, _render

    for recorded in (False, True):
        read = SimpleNamespace(
            rows=[{"item": "READY", "lane": "lane", "note": ""}],
            move_rows=[{"verb": "RESUME", "lane": "dead"}, {"verb": "NUDGE", "lane": "live"}],
            lane_plan={
                "chains": [{"id": "c1", "items": ["READY", "SUCCESSOR"], "after": ["SUCCESSOR"]}]
            },
            events=[Event(kind="dispatch.paused", subject="dispatch", data={"paused": recorded})]
            if recorded
            else [],
            cfg=cfg,
        )
        cfg.dispatch.enabled = recorded
        _apply_drain(read)
        text = _render(read.rows, read.move_rows, read.lane_plan["chains"], [])
        assert read.rows == []
        assert [move["verb"] for move in read.move_rows] == ["NUDGE"]
        assert read.lane_plan["chains"] == []
        assert "READY" not in text and "RESUME" not in text and "SUCCESSOR" not in text
        cfg.dispatch.enabled = True


def test_unrelated_appends_keep_dedupe_and_pause_index_bounded(repo, monkeypatch):
    run_cli(repo, "init")
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    log = EventLog(repo, "controller")
    depth = [0]
    original_tx = EventLog.transaction

    @contextmanager
    def observed_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    original_read = EventLog.read_all

    def guarded_read(self, *args, **kwargs):
        assert not depth[0], "unrelated appends forced full log reads inside the writer lock"
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(EventLog, "transaction", observed_tx)
    monkeypatch.setattr(EventLog, "read_all", guarded_read)
    for agent in ("controller", "other-controller"):
        EventLog(repo, agent).append("session.note", "worker", {"text": "unrelated heartbeat"})
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert len([e for e in log.read_all() if e.kind == "dispatch.acted"]) == 1
    marker = log.root / ".ddflow" / "local" / "dispatch-state-v1" / "paused.json"
    from ddflow.infra import fsio as FS

    assert FS.read_json(marker)["paused"] is False


def _cached_pause_transition(repo, desired):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra import fsio as FS

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    if not desired:
        assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    assert dispatch(repo, agent="controller", pause=desired, briefs=False).exit == 0
    log = EventLog(repo, "controller")
    flags = [ev.data["paused"] for ev in log.read_all() if ev.kind == "dispatch.paused"]
    marker = dispatch_api._index_dir(repo) / "paused.json"
    assert FS.read_json(marker)["proof"]["format"] == "sha256-prefix-v1"
    return log, marker, flags


def _rewrite_latest_pause_prefix(log, desired):
    from ddflow.api import dispatch as dispatch_api

    shard = log.shard
    before_size = shard.stat().st_size
    before_highs = [(name, high) for name, _size, high in dispatch_api._shard_mark(log)]
    rows = [json.loads(row) for row in shard.read_bytes().splitlines()]
    pause_indices = [i for i, ev in enumerate(rows) if ev.get("kind") == "dispatch.paused"]
    assert pause_indices
    latest = rows[pause_indices[-1]]
    assert latest["data"]["paused"] is desired
    latest["data"]["paused"] = not desired
    latest["data"]["restore_note"] = "rewritten prefix must be rehashed" * 8
    shard.write_bytes(
        b"\n".join(json.dumps(ev, separators=(",", ":")).encode() for ev in rows) + b"\n"
    )
    assert shard.stat().st_size > before_size
    assert [(name, high) for name, _size, high in dispatch_api._shard_mark(log)] == before_highs


@pytest.mark.parametrize("desired", [True, False])
def test_rewritten_prefix_invalidates_cached_pause_despite_growing_mark(repo, desired):
    from ddflow.infra import fsio as FS

    log, marker_path, before_flags = _cached_pause_transition(repo, desired)
    _rewrite_latest_pause_prefix(log, desired)
    corrected = dispatch(repo, agent="controller", pause=desired, briefs=False)
    assert corrected.exit == 0
    flags = [ev.data["paused"] for ev in log.read_all() if ev.kind == "dispatch.paused"]
    assert flags == [*before_flags[:-1], not desired, desired]
    assert FS.read_json(marker_path)["paused"] is desired
    assert corrected.data["state"] == ("paused" if desired else "work")
    if desired:
        assert corrected.data["starts"] == []
        assert not [a for a in corrected.data["actions"] if a["verb"] in {"refill", "resume"}]


@pytest.mark.parametrize(
    "saved_clock",
    [
        {"lamport": "5", "agent": "prior-owner", "id": "prior"},
        {"lamport": 0, "agent": None, "id": "prior"},
    ],
)
def test_malformed_saved_clock_cannot_override_order(tmp_path, saved_clock):
    from ddflow.api.dispatch_pause import _newer_pause_flag

    path = tmp_path / "restored.jsonl"
    record = {"kind": "dispatch.paused", "subject": "dispatch", "data": {"paused": False}}
    record["id"] = Event.from_json(json.dumps(record)).compute_id()
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    log = SimpleNamespace(
        mark=lambda **_kwargs: SimpleNamespace(shards=[(path.name, path.stat().st_size, 1)]),
        shards=lambda: [path],
    )
    assert _newer_pause_flag(log, [(path.name, 0, 0)], True, saved_clock) is None


def test_full_replay_rejects_missing_agent_type():
    from ddflow.api.dispatch_pause import _pause_transition

    malformed = Event(kind="dispatch.paused", subject="dispatch", agent=None, data={"paused": True})
    with pytest.raises(ValueError, match="agent"):
        _pause_transition([malformed])


def test_restored_shard_with_older_pause_cannot_override_newer_cache(repo):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra import fsio as FS
    from ddflow.services.dispatch import actions as action_service

    run_cli(repo, "init")
    EventLog(repo, "seed").append("session.note", "seed", {"text": "earlier global event"})
    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    log = EventLog(repo, "controller")
    assert FS.read_json(dispatch_api._index_dir(repo) / "paused.json")["paused"] is True
    restored = EventLog(repo, "restored-controller")
    restored.append("dispatch.paused", "dispatch", {"paused": False, "restored": True})
    rows = restored.shard.read_text(encoding="utf-8").splitlines()
    event = json.loads(rows[-1])
    event["lamport"] = 0
    event["id"] = Event.from_json(json.dumps(event)).compute_id()
    rows[-1] = json.dumps(event, separators=(",", ":"))
    restored.shard.write_text("\n".join(rows) + "\n", encoding="utf-8")

    assert action_service.is_paused(log.read_all()) is True
    assert dispatch_api._pause_state(log) is True
    drained = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert drained.data["state"] == "paused"
    assert drained.data["starts"] == []
    assert not [a for a in drained.data["actions"] if a["verb"] in {"refill", "resume"}]


def test_contemporaneous_restored_resume_does_not_reactivate_work(repo):
    from ddflow.api import dispatch as api
    from ddflow.core.events import Event
    from ddflow.infra import fsio as FS

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    EventLog(repo, "clock-bootstrap").append("session.note", "seed", {"text": "older event"})
    assert api.dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    log = EventLog(repo, "controller")
    live_ticket = api._pause_transition(log.read_all())
    assert live_ticket is not None

    restored = EventLog(repo, "controller")
    restored.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    rows = restored.shard.read_text(encoding="utf-8").splitlines()
    restored_record = json.loads(rows[-1])
    older_lamport = max(0, live_ticket["lamport"] - 1)
    restored_record["lamport"] = older_lamport
    restored_record["id"] = Event.from_json(json.dumps(restored_record)).compute_id()
    rows[-1] = json.dumps(restored_record, separators=(",", ":"))
    restored.shard.write_text("\n".join(rows) + "\n", encoding="utf-8")
    marks = api._shard_mark(log)
    stale_checkpoint = {
        "paused": False,
        "controller": "controller",
        "mark": marks,
        "proof": api._make_pause_proof(log, marks),
        "transition": {
            "lamport": older_lamport,
            "agent": live_ticket["agent"],
            "id": restored_record["id"],
        },
    }
    FS.atomic_write(
        api._index_dir(repo) / "paused.json",
        json.dumps(stale_checkpoint, sort_keys=True),
    )

    assert older_lamport < live_ticket["lamport"]
    # A restored ticket lacks the winning flag, so the bounded cache cannot prove it.
    assert api._pause_state(log) is None

    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.data["state"] == "paused"
    assert result.data["starts"] == []
    assert not [a for a in result.data["actions"] if a["verb"] in {"refill", "resume", "recover"}]
    assert api._pause_state(log) is True
    assert FS.read_json(api._index_dir(repo) / "paused.json")["transition"] == live_ticket


def test_legacy_or_wrong_pause_proof_cannot_authorize_warm_cache(repo):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra import fsio as FS

    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    assert dispatch(repo, agent="controller", pause=False, briefs=False).exit == 0
    log = EventLog(repo, "controller")
    marker_path = dispatch_api._index_dir(repo) / "paused.json"
    valid = FS.read_json(marker_path)
    assert dispatch_api._pause_state(log) is False
    for proof in (None, {"format": "old"}, {"format": "sha256-prefix-v1", "digests": []}):
        FS.atomic_write(marker_path, json.dumps({**valid, "proof": proof}))
        assert dispatch_api._pause_state(log) is None
    stale = {**valid, "proof": {**valid["proof"], "digests": {}}}
    FS.atomic_write(marker_path, json.dumps(stale))
    assert dispatch_api._pause_state(log) is None
