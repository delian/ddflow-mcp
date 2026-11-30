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
