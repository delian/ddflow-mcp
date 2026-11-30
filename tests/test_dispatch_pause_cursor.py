"""Pause cursor advancement and bounded finalization after unrelated appends."""

from __future__ import annotations

from types import SimpleNamespace

from conftest import run_cli

from ddflow.api import dispatch as api
from ddflow.api import dispatch_pause as pause
from ddflow.infra.log import EventLog


def test_verified_checkpoint_rebases_proof_before_bounded_finalization(repo, monkeypatch):
    run_cli(repo, "init")
    assert (
        api.dispatch(repo, agent="controller", pause=True, briefs=False).data["state"] == "paused"
    )
    log = EventLog(repo, "controller")
    assert api._rebuild_index(log) is not None
    initial = api.FS.read_json(api._index_dir(repo) / "paused.json")
    for index in range(3):
        log.append("dispatch.acted", "cursor", {"index": index, "padding": "x" * 32})

    before = api._shard_mark(log)
    assert before != initial["mark"]
    checkpoint = pause._verified_pause_checkpoint(log, lambda: None)
    assert checkpoint is not None
    assert checkpoint["mark"] == before
    assert checkpoint["current_mark"] == before
    assert checkpoint["proof"] == pause._make_pause_proof(log, before)

    windows = []
    real_read = pause._appended_events

    def observe(path, offset, size):
        windows.append((path, offset, size))
        return real_read(path, offset, size)

    monkeypatch.setattr(pause, "_appended_events", observe)
    with log.transaction() as value:
        value.append("dispatch.acted", "cursor:audit", {"tick": "one"})
        assert pause._pause_with_transition(log, checkpoint, pause._newer_pause_flag) is True
    assert windows
    expected_offsets = {name: size for name, size, _high in before}
    for path, offset, size in windows:
        assert offset == expected_offsets[path.name]
        assert 0 < size - offset <= pause._PENDING_MAX_BYTES


def test_resume_refresh_restores_retained_legacy_projection(repo, monkeypatch):
    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "controller"})
    rows = [{"item": "READY", "lane": "controller", "note": "ready"}]
    moves = [{"verb": "RESUME", "lane": "controller", "text": "resume"}]
    plan = {"chains": [{"id": "ready-chain", "after": ["READY"]}]}
    read = SimpleNamespace(
        log=log,
        cfg=SimpleNamespace(dispatch=SimpleNamespace(enabled=True)),
        events=log.read_all(),
        rows=rows,
        move_rows=moves,
        lane_plan=plan,
    )
    api._apply_drain(read)
    assert read.rows == [] and read.move_rows == []
    assert read.lane_plan["chains"] == []

    seen = []

    def restore(current):
        seen.append((current.rows, current.move_rows, current.lane_plan))
        return {
            "actions": [{"verb": "refill"}],
            "starts": current.rows,
            "chains": current.lane_plan,
        }

    monkeypatch.setattr(api, "_stream", restore)
    # The advisory filter's own behavior is not the object of this projection probe.
    monkeypatch.setattr(api, "_allowed_resume_moves", lambda rows, _actions: rows)
    EventLog(repo, "peer").append(
        "dispatch.paused", "dispatch", {"paused": False, "controller": "peer"}
    )

    stream = {"actions": []}
    assert api._refresh_pause_projection(read, stream) is False
    assert stream["starts"] is rows
    assert stream["chains"] is plan
    assert read.rows is rows and read.move_rows is moves and read.lane_plan is plan
    assert seen == [(rows, moves, plan)]


def test_removed_winner_shard_disallows_stale_cached_flag(repo):
    log = EventLog(repo, "a")
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "a"})
    old_shards = set(log.shards())
    EventLog(repo, "z").append("dispatch.paused", "dispatch", {"paused": False, "controller": "z"})
    winning_shard = next(path for path in log.shards() if path not in old_shards)
    before = api._shard_mark(log)
    event = next(
        event
        for event in reversed(log.read_all())
        if event.kind == "dispatch.paused" and event.data.get("paused") is False
    )
    winner = {"lamport": event.lamport, "agent": event.agent, "id": event.id or event.compute_id()}
    assert pause._newer_pause_flag(log, before, False, winner) is False
    # Ordinary unchanged history and a non-pause empty bootstrap remain valid.
    bootstrap = EventLog(repo / "bootstrap", "controller")
    bootstrap.append("dispatch.acted", "bootstrap", {})
    assert pause._newer_pause_flag(bootstrap, [], False) is False

    winning_shard.unlink()
    assert pause._newer_pause_flag(log, before, False, winner) is None


def test_cold_audit_locations_use_shared_fingerprint_port(repo, monkeypatch):
    log = EventLog(repo, "controller")
    log.append("dispatch.acted", "audit", {"fingerprint": "audit-port"})
    original = pause.ACT.acted_fingerprints
    calls = []

    def observed(events):
        batch = list(events)
        calls.extend(batch)
        return original(batch)

    monkeypatch.setattr(pause.ACT, "acted_fingerprints", observed)
    locations = pause._audit_locations(log)
    assert any(
        event.kind == "dispatch.acted" and event.data.get("fingerprint") == "audit-port"
        for event in calls
    )
    assert "audit-port" in locations
    assert api._audit_is_proven(log, "audit-port", locations["audit-port"])


def _assert_cold_paused_tick(repo, log, before):
    following = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert following.data["state"] == "paused"
    assert following.data["starts"] == []
    after = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert len(after) - len(before) <= 1
    added = [event for event in after if event not in before]
    if added:
        fingerprint = added[0].data["fingerprint"]
        locator = pause._audit_locations(log).get(fingerprint)
        assert locator is not None
        assert api._audit_is_proven(log, fingerprint, locator)
    repeated = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert repeated.data["state"] == "paused"
    audits = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert audits == after
    assert len({event.data["fingerprint"] for event in audits}) == len(audits)


def test_large_new_shard_is_not_read_under_append_transaction(repo, monkeypatch):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    assert (
        api.dispatch(repo, agent="controller", pause=True, briefs=False).data["state"] == "paused"
    )
    assert api.dispatch(repo, agent="controller", pause=False, briefs=False).data["state"] == "work"
    assert api.dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    log = EventLog(repo, "controller")
    before = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    checkpoint = pause._verified_pause_checkpoint(log, lambda: api._rebuild_index(log))
    assert checkpoint is not None
    assert checkpoint["paused"] is False
    assert checkpoint.get("transition") is not None
    assert (
        pause._newer_pause_flag(
            log, checkpoint["current_mark"], checkpoint["paused"], checkpoint.get("transition")
        )
        is False
    )

    EventLog(repo, "peer").append(
        "dispatch.paused",
        "dispatch",
        {"paused": True, "controller": "peer", "padding": "x" * 5000},
    )

    def reject_read(*_args):
        raise AssertionError("oversized tail was read under the append transaction")

    original_tail = pause.TAIL.tail_bytes
    monkeypatch.setattr(pause.TAIL, "tail_bytes", reject_read)
    with log.transaction():
        assert (
            pause._newer_pause_flag(
                log, checkpoint["current_mark"], checkpoint["paused"], checkpoint.get("transition")
            )
            is None
        )

    monkeypatch.setattr(pause.TAIL, "tail_bytes", original_tail)
    _assert_cold_paused_tick(repo, log, before)
