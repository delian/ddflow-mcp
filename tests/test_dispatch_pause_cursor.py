"""Pause cursor advancement and bounded finalization after unrelated appends."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api import dispatch as api
from ddflow.api import dispatch_pause as pause
from ddflow.api.dispatch import dispatch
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

    def observe(path, offset, size, *, limit=pause._PENDING_MAX_BYTES):
        windows.append((path, offset, size))
        return real_read(path, offset, size, limit=limit)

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


def _genuinely_rebased_checkpoint(log):
    earlier = api._shard_mark(log)
    assert run_cli(log.root, "config", "dispatch.derived_marker_max_bytes", "65536")[0] == 0
    for index in range(40):
        EventLog(log.root, f"peer-{index:02d}").append(
            "session.note", "worker", {"text": "unrelated heartbeat"}
        )
    # Establish a valid full-prefix proof before lowering the budget. This isolates
    # overflow finalization from the separately-tested stale-proof repair.
    assert api._rebuild_index(log) is False
    checkpoint = pause._verified_pause_checkpoint(log, lambda: api._rebuild_index(log))
    assert checkpoint is not None
    assert checkpoint["current_mark"] != earlier
    assert checkpoint["paused"] is False
    marks = checkpoint["current_mark"]
    assert checkpoint["mark"] == marks
    assert checkpoint["proof"] == pause._make_pause_proof(log, marks)
    return checkpoint


def test_warm_marker_budget_exceeded_is_bounded_and_reuses_audit(repo):
    run_cli(repo, "init")
    fingerprint = "a" * 24
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    assert api._rebuild_index(log) is False
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    assert api._begin_tick(log, stream) == "reserve"
    pending, done = api._tick_paths(repo, fingerprint)
    assert pending.exists()
    assert not done.exists()
    checkpoint = _genuinely_rebased_checkpoint(log)
    prior_pause = (api._index_dir(repo) / "paused.json").read_bytes()
    assert run_cli(repo, "config", "dispatch.derived_marker_max_bytes", "4096")[0] == 0
    required_pause = {
        "paused": False,
        "controller": log.agent_id,
        "mark": checkpoint["current_mark"],
        "proof": checkpoint["proof"],
    }
    with pytest.raises(
        ValueError, match=r"derived checkpoint exceeds dispatch\.derived_marker_max_bytes"
    ):
        pause._encode_marker(log, required_pause, sort_keys=True)

    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": log.agent_id,
            "state": stream["state"],
            "actions": len(stream["actions"]),
        },
    )
    with log.transaction():
        result = api._complete_marker_locked(log, stream, done, pending, checkpoint)
    assert result is False
    assert pending.exists()
    assert (api._index_dir(repo) / "paused.json").read_bytes() == prior_pause
    locator = pause._audit_locations(log)[fingerprint]
    assert api._audit_is_proven(log, fingerprint, locator)

    assert run_cli(repo, "config", "dispatch.derived_marker_max_bytes", "65536")[0] == 0
    assert api._complete_marker_locked(log, stream, done, pending, checkpoint) is True
    assert not pending.exists()
    assert json.loads(done.read_text())["fingerprint"] == fingerprint
    audits = [
        event
        for event in log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1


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
    assert before["mark"] == [list(shard) for shard in log.mark(clock=True).shards]
    assert cached_pause["paused"] is False and cached_pause["mark"] == before["mark"]
    real_highs = [shard[2] for shard in before["mark"]]
    assert real_highs and all(0 < high == real_highs[0] for high in real_highs)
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


@pytest.mark.parametrize("matching_cursor", [False, True])
def test_torn_pause_evidence_blocks_plan_and_matching_cursor(repo, matching_cursor):
    from conftest import run_cli

    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    before = api.dispatch(repo, agent="controller", briefs=False)
    assert before.exit == 0
    assert any(row["verb"] == "refill" for row in before.data["actions"])

    log = EventLog(repo, "controller")
    with log.shard.open("ab") as shard:
        shard.write(b'{"kind": "dispatch.paused", "data": {"paused": true}\n')
    since = before.data["fingerprint"] if matching_cursor else ""
    result = api.dispatch(repo, agent="controller", briefs=False, since=since)

    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["unchanged"] is not True
    assert not result.data["starts"]
    (wait,) = result.data["actions"]
    assert wait["verb"] == "wait" and wait["blocker"]["kind"] == "cold_dispatch_proof"


def test_disabled_dispatch_keeps_permitted_completion_actions(repo, cfg):
    from ddflow.api import dispatch_admission as admission
    from ddflow.services import orchestrator as ORCH
    from ddflow.services.dispatch import actions as ACT

    cfg.dispatch.act["complete"] = "ask"

    def contract(disabled, paused):
        cfg.dispatch.enabled = not disabled
        rows = admission._admit_rows(
            cfg,
            [ORCH.Act("complete", "MERGED", why="merged but not completed")],
            "controller",
            0,
            repo=repo,
        )
        return ACT.contract(
            cfg,
            rows,
            rest=ACT.Rest(paused=paused or disabled),
            controller="controller",
            repo=repo,
        )

    disabled = contract(disabled=True, paused=False)
    paused = contract(disabled=False, paused=True)
    assert disabled["actions"] == paused["actions"]
    (complete,) = disabled["actions"]
    assert complete["verb"] == "complete" and complete["mode"] == "ask"
    cfg.dispatch.act["complete"] = "off"
    assert [row["verb"] for row in contract(disabled=True, paused=False)["actions"]] == ["wait"]
    cfg.dispatch.act["resume"] = "off"
    (resume,) = admission._admit_rows(
        cfg, [ORCH.Act("resume", "PAUSED")], "controller", 0, repo=repo
    )
    assert resume["mode"] == "off"


@pytest.mark.parametrize("cold", [False, True])
def test_stale_audit_id_cannot_dedupe_or_recover_tick(repo, cold):
    from ddflow.services.dispatch import actions as ACT

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0
    fingerprint = first.data["fingerprint"]
    log = EventLog(repo, "controller")
    original = log.shard.read_bytes()
    tampered = original.replace(b'"actions":1', b'"actions":2', 1)
    assert tampered != original and len(tampered) == len(original)
    log.shard.write_bytes(tampered)
    if cold:
        _pending, done = api._tick_paths(repo, fingerprint)
        done.unlink(missing_ok=True)
        for name in ("ready.json", "paused.json"):
            (api._index_dir(repo) / name).unlink(missing_ok=True)

    recovered = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert fingerprint not in ACT.acted_fingerprints(log.read_all())
    assert recovered.exit == 2 and recovered.data["state"] == "blocked"
    events = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert len(events) == 1 and events[0].data["fingerprint"] == fingerprint


def test_capacity_blocked_refill_retains_dispatch_recheck(repo, cfg):
    from ddflow.services import orchestrator as ORCH
    from ddflow.services.dispatch import actions as ACT

    cfg.dispatch.act = {**cfg.dispatch.act, "refill": "ask"}

    def render(capacity_blocked):
        source = ORCH.action_row(
            cfg,
            ORCH.Act("fill", "READY", "ready"),
            owner="controller",
            now=100,
            repo=str(repo),
            capacity_blocked=capacity_blocked,
        )
        action = ACT.contract(cfg, [source], controller="controller", repo=repo)["actions"][0]
        return source, action

    blocked_source, blocked = render(True)
    assert blocked_source["state"] == "operator_unavailable"
    assert blocked["next_call"] == blocked_source["next_call"]
    assert blocked["question"] == blocked_source["question"]
    assert blocked["next_call"]["mcp"]["tool"] == "ddflow_dispatch"

    available, refill = render(False)
    assert available["state"] == "actionable"
    assert refill["next_call"]["mcp"]["tool"] == "ddflow_claim"
    assert "ddflow claim" in refill["next_call"]["cli"]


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
