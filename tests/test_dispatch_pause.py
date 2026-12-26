"""Pause/resume ordering and bounded cache regressions for dispatch."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.adapters import proc as PROC
from ddflow.api.dispatch import dispatch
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

    unchanged = api._dispatch_result(read, blocked_fingerprint)
    assert unchanged.exit == 2
    assert unchanged.data["state"] == "blocked"
    assert unchanged.data["unchanged"] is True
    assert unchanged.data["fingerprint"] == blocked_fingerprint
    assert unchanged.data["actions"] == []
    assert pending.exists() and not done.exists()
    assert not [e for e in read.log.read_all() if e.kind == "dispatch.acted"]

    PROC.signal_pid(owner.pid, 9)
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
    rebuilt = api.FS.read_json(done)
    assert rebuilt["fingerprint"] == stream["fingerprint"]
    assert rebuilt["tick_id"] == stream["tick_id"]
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
    preserved = api.FS.read_json(pending)
    assert preserved["reservation_id"] == "foreign-reservation"
    assert preserved["tick_id"] == stream["tick_id"]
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
    assert pause_api._pause_state(log) is False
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

    log, fingerprint, paused_path, done = _build_large_markers(repo)
    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 0
    assert result.data["fingerprint"] == fingerprint
    assert paused_path.stat().st_size > api._PENDING_MAX_BYTES
    assert api._pause_state(log) is False
    audits = [
        event
        for event in log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1 and done.exists()
    marker = api.FS.read_json(paused_path)
    marker["proof"]["digests"] = {
        name: "0" * len(value) for name, value in marker["proof"]["digests"].items()
    }
    api.FS.atomic_write(paused_path, json.dumps(marker))
    assert api._pause_state(log) is None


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
    # One instant for the plan and the tick: the fingerprint holds `now // lease.ttl_s`, so
    # two wall-clock readings across a bucket's end name two different ticks (B68dc5d84b4).
    now = api.CLOCK.wall()
    planned = dispatch(repo, agent="controller", mode="plan", briefs=False, now=now)
    fingerprint = planned.data["fingerprint"]
    stream = {"fingerprint": fingerprint, "tick_id": planned.data["tick_id"]}
    assert api._begin_tick(EventLog(repo, "other-session"), stream) == "reserve"
    _pending, _done = api._tick_paths(repo, fingerprint)
    reservation_before = api.FS.read_json(_pending)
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
        blocked = dispatch(repo, agent="controller", mode="tick", briefs=False, now=now)
        assert blocked.exit == 2
        assert blocked.data["actions"][0]["mode"] == "off"
        assert _pending.exists()
        assert api.FS.read_json(_pending) == reservation_before


def test_wait_modes_survive_a_ttl_boundary_between_plan_and_tick(repo, monkeypatch):
    """B68dc5d84b4: the tick fingerprint holds `now // lease.ttl_s`. A test that reads the
    wall clock separately for the plan and the tick fails whenever a bucket ends between
    them; here one always does."""
    import ddflow.api.dispatch as api
    from ddflow.config import Config

    ttl = Config.load(repo).lease.ttl_s
    boundary = (int(time.time()) // ttl + 1) * ttl
    readings = iter([boundary - 1])
    monkeypatch.setattr(
        api, "CLOCK", SimpleNamespace(wall=lambda: next(readings, boundary + 1))
    )

    test_wait_modes_and_budget_preserve_bounded_inspection(repo, "off", 8, "off", "wait", 0)


def test_rebuild_returns_valid_unpaused_boolean_not_unavailability(repo):
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    log.append("session.note", "fixture", {"text": "unrelated progress"})

    assert api._rebuild_index(log) is False
    assert api._pause_state(log) is False
