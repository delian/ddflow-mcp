"""Pause cursor advancement and bounded finalization after unrelated appends."""

from __future__ import annotations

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
