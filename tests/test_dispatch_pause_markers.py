"""Pause evidence, marker proofs and cold replay regressions.

Split from test_dispatch_pause.py at test_malformed_append_never_reuses_cached_pause;
function names, parameters and test bodies are preserved.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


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
    incumbent = json.loads(pending.read_text())
    assert _begin_tick(read.log, stream) == "reserve"
    resumed_pending = json.loads(pending.read_text())
    assert resumed_pending["tick_id"] == incumbent["tick_id"]
    assert resumed_pending["reservation_id"] == incumbent["reservation_id"]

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


@pytest.mark.parametrize("failure", ["budget", "io"])
def test_applied_resume_reports_checkpoint_failure_without_actions(repo, monkeypatch, failure):
    from ddflow.api import dispatch as api

    log, marker, before_flags = _cached_pause_transition(repo, True)
    if failure == "budget":
        assert run_cli(repo, "config", "--set", "dispatch.derived_marker_max_bytes", "4096")[0] == 0
        assert marker.stat().st_size < 4096
        for index in range(48):
            EventLog(repo, f"growth-{index}").append(
                "session.note", "fixture", {"text": "grow mark"}
            )
    else:
        original_write = api.FS.atomic_write

        def fail_pause_checkpoint(path, *args, **kwargs):
            if path == marker:
                raise OSError("simulated pause checkpoint write failure")
            return original_write(path, *args, **kwargs)

        monkeypatch.setattr(api.FS, "atomic_write", fail_pause_checkpoint)

    result = dispatch(repo, agent="controller", mode="tick", pause=False, briefs=False)

    flags = [ev.data["paused"] for ev in log.read_all() if ev.kind == "dispatch.paused"]
    assert flags == [*before_flags, False]
    assert result.exit == 2
    assert "Dispatch resumed" in result.data["text"]
    assert "pause checkpoint" in result.data["text"]
    assert result.data["starts"] == [] and result.data["moves"] == []
    assert result.data["state"] == "blocked"
    (wait,) = result.data["actions"]
    assert wait["verb"] == "wait" and wait["blocker"]["kind"] == "pause_checkpoint"
    assert wait["retry_after_s"] == result.data["next_in_s"]
    assert wait["next_call"]["mcp"]["arguments"]["plan"] is True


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
    ("saved_clock", "expected"),
    [
        ({"lamport": "5", "agent": "prior-owner", "id": "prior"}, None),
        ({"lamport": 5, "agent": None, "id": "prior"}, None),
        ({"lamport": 5, "agent": "prior-owner", "id": "prior"}, False),
    ],
)
def test_malformed_saved_clock_cannot_override_order(tmp_path, saved_clock, expected):
    from ddflow.api.dispatch_pause import _newer_pause_flag

    path = tmp_path / "restored.jsonl"
    record = {
        "kind": "dispatch.paused",
        "subject": "dispatch",
        "agent": "restored-owner",
        "lamport": 6,
        "data": {"paused": False},
    }
    record["id"] = Event.from_json(json.dumps(record)).compute_id()
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    log = SimpleNamespace(
        mark=lambda **_kwargs: SimpleNamespace(shards=[(path.name, path.stat().st_size, 6)]),
        shards=lambda: [path],
    )
    assert _newer_pause_flag(log, [(path.name, 0, 0)], True, saved_clock) is expected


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
    digests = dict(valid["proof"]["digests"])
    name = next(iter(digests))
    digests[name] = "0" * len(digests[name])
    FS.atomic_write(
        marker_path, json.dumps({**valid, "proof": {**valid["proof"], "digests": digests}})
    )
    assert dispatch_api._pause_state(log) is None
    current_marks = dispatch_api._shard_mark(log)
    legacy = {
        key: value
        for key, value in {
            **valid,
            "mark": current_marks,
            "proof": dispatch_api._make_pause_proof(log, current_marks),
        }.items()
        if key != "transition"
    }
    FS.atomic_write(marker_path, json.dumps(legacy))
    assert dispatch_api._pause_state(log) is None
