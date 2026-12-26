"""Dispatch rebuilds, rejected candidates and cold-index rollback tests."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog

pytest_plugins = "test_lane_owner_epoch"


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


def test_malformed_older_pause_flag_blocks_a_later_transition(repo):
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": None})
    log.append("dispatch.paused", "dispatch", {"paused": False})
    flags = [event for event in log.read_all() if event.kind == "dispatch.paused"]

    result = dispatch(repo, agent="controller", pause=True, briefs=False)

    assert result.exit == 2 and result.data["state"] == "blocked"
    assert [event for event in log.read_all() if event.kind == "dispatch.paused"] == flags
    assert not (api._index_dir(repo) / "paused.json").exists()


def test_missing_index_directory_recovers_a_durable_audit_once(repo):
    from ddflow.api import dispatch as api
    from ddflow.infra.fsio import rmtree_owned

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    now = time.time()  # one instant: the fingerprint names the lease window (B03dca7936a)
    first = dispatch(repo, agent="controller", mode="tick", briefs=False, now=now)
    assert first.exit == 0, first.reason
    rmtree_owned(api._index_dir(repo))
    assert not api._index_dir(repo).exists()

    second = dispatch(repo, agent="controller", mode="tick", briefs=False, now=now)

    assert second.exit == 0, second.reason
    assert second.data["fingerprint"] == first.data["fingerprint"]
    _pending, done = api._tick_paths(repo, first.data["fingerprint"])
    assert done.exists()
    audits = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert len(audits) == 1
    assert audits[0].data["fingerprint"] == first.data["fingerprint"]


@pytest.mark.parametrize("remove_done", [False, True], ids=["warm", "rebuild"])
def test_failed_audit_recovers_a_concurrently_finished_tick(repo, monkeypatch, remove_done):
    from ddflow.api import dispatch as api

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    original = api._audit_tick

    def finish_before_the_caller_rechecks(read, stream):
        assert original(read, stream) is True
        pending, done = api._tick_paths(repo, stream["fingerprint"])
        assert not pending.exists()
        if remove_done:
            done.unlink()
        return False

    monkeypatch.setattr(api, "_audit_tick", finish_before_the_caller_rechecks)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 0, result.reason
    assert any(action.get("item") == "READY" for action in result.data["actions"])
    (audit,) = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert result.data["fingerprint"] == audit.data["fingerprint"]
    _pending, done = api._tick_paths(repo, result.data["fingerprint"])
    assert done.exists()


@pytest.mark.parametrize("replacement", ["malformed", "other-tick"])
def test_failed_audit_never_invents_a_wait_for_a_replaced_marker(repo, monkeypatch, replacement):
    from ddflow.api import dispatch as api

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    saved = []

    def lose_reservation(_read, stream):
        pending, _done = api._tick_paths(repo, stream["fingerprint"])
        pending.parent.mkdir(parents=True, exist_ok=True)
        marker = "{broken"
        if replacement == "other-tick":
            marker = json.dumps(
                {
                    "fingerprint": stream["fingerprint"],
                    "tick_id": "tick:another-tick",
                    "reservation_id": "unrelated-marker",
                    "reservation": {"session": "another-controller"},
                }
            )
        pending.write_text(marker, encoding="utf-8")
        saved.append((pending, marker))
        return False

    monkeypatch.setattr(api, "_audit_tick", lose_reservation)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 2 and result.data["state"] == "blocked"
    (wait,) = result.data["actions"]
    assert wait["blocker"]["kind"] == "cold_dispatch_proof"
    ((pending, marker),) = saved
    assert pending.read_text(encoding="utf-8") == marker
    assert not any(e.kind == "dispatch.acted" for e in EventLog(repo).read_all())


def test_unavailable_audit_index_returns_a_cold_wait_without_raising(repo, monkeypatch):
    from ddflow.api import dispatch as api

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    ready = api._index_dir(repo) / "ready.json"
    exists = Path.exists

    def checked(path):
        if path == ready:
            raise PermissionError("fixture index access denied")
        return exists(path)

    monkeypatch.setattr(Path, "exists", checked)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert result.exit == 2 and result.data["state"] == "blocked"
    (wait,) = result.data["actions"]
    assert wait["blocker"]["kind"] == "cold_dispatch_proof"
    assert not any(e.kind == "dispatch.acted" for e in EventLog(repo).read_all())


def test_warm_done_marker_proves_its_durable_audit_once(repo):
    from ddflow.api import dispatch as api
    from ddflow.api.dispatch_reservation import _done_tick

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 0, result.reason
    fingerprint = result.data["fingerprint"]
    _pending, done = api._tick_paths(repo, fingerprint)
    log = EventLog(repo, "controller")
    (durable,) = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    checked = []

    def check_audit(log, named_fingerprint, locator):
        checked.append((named_fingerprint, locator["id"]))
        return api._audit_is_proven(log, named_fingerprint, locator)

    assert _done_tick(log, done, fingerprint, check_audit) == "done"
    assert checked == [(fingerprint, durable.id)]


def test_audit_proof_requires_lf_and_preserves_earlier_locators(repo):
    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    valid_fingerprint, partial_fingerprint = "a" * 24, "b" * 24
    for fingerprint in (valid_fingerprint, partial_fingerprint):
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "controller": "fixture",
                "state": "work",
                "actions": 1,
            },
        )
    locators = api._audit_locations(log)
    original = log.shard.read_bytes()
    assert original.endswith(b"\n")
    assert all(
        api._audit_is_proven(log, fingerprint, locators[fingerprint])
        for fingerprint in (valid_fingerprint, partial_fingerprint)
    )

    log.shard.write_bytes(original[:-1])
    remaining = api._audit_locations(log)
    assert valid_fingerprint in remaining and partial_fingerprint not in remaining
    assert api._audit_is_proven(log, valid_fingerprint, remaining[valid_fingerprint])
    assert not api._audit_is_proven(log, partial_fingerprint, locators[partial_fingerprint])

    log.shard.write_bytes(original)
    assert api._audit_is_proven(log, partial_fingerprint, locators[partial_fingerprint])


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


def test_audit_proof_helpers_match_facade_contract(repo):
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_proof

    fingerprint = "c" * 24
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "fixture",
            "state": "work",
            "actions": 1,
        },
    )
    facade = api._audit_locations(log)
    assert dispatch_proof._audit_locations(log, api._audit_locator) == facade
    locator = facade[fingerprint]
    assert set(locator) == {"id", "shard", "offset", "bytes", "digest"}
    assert api._audit_is_proven(log, fingerprint, locator)
    window = api._audit_window(log, locator)
    assert dispatch_proof._read_audit_window(log, window) == api._read_audit_window(log, window)


def test_verified_reader_helper_preserves_event_log_contract(repo):
    from ddflow.infra.log._read_verified import read_verified

    log = EventLog(repo, "controller")
    log.append("session.note", "fixture", {"detail": "one"})
    log.append("session.note", "fixture", {"detail": "two"})
    expected = log.read_verified()

    assert read_verified(log) == expected
    assert [event.data["detail"] for event in expected[0] if event.subject == "fixture"] == [
        "one",
        "two",
    ]
    assert expected[1][0][0] == "controller.jsonl"
    assert log.skipped_lines == 0


@pytest.mark.parametrize("hard_stop", [False, True])
def test_late_stop_or_disable_never_returns_launch_work(repo, monkeypatch, hard_stop):
    from conftest import run_cli

    from ddflow.api import dispatch as api
    from ddflow.services.dispatch import actions as ACT

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    original_stream = api._stream
    transitions = []

    def late_stream(read):
        transitions.append("stop" if hard_stop else "disable")
        if hard_stop:
            marker = ACT.stop_path(repo)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("operator stopped\n", encoding="utf-8")
        else:
            assert run_cli(repo, "config", "dispatch.enabled", "false")[0] == 0
        return original_stream(read)

    monkeypatch.setattr(api, "_stream", late_stream)
    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert transitions
    assert result.data["starts"] == [] and result.data["moves"] == []
    assert result.data["chains"]["chains"] == []
    if hard_stop:
        assert result.exit == 3 and result.data["state"] == "killed"
        assert not any(
            action["verb"] in {"refill", "recover", "resume"} for action in result.data["actions"]
        )
    else:
        assert result.exit == 2
        assert not any(
            action.get("mode") == "auto" and action.get("state") == "actionable"
            for action in result.data["actions"]
        )


def test_advisory_yield_does_not_disappear_when_unrelated_resume_ask_is_present(repo, cfg):
    from ddflow.api.dispatch_projection import _allowed_resume_moves
    from ddflow.services import orchestrator as ORCH

    resume = ORCH.action_row(
        cfg,
        ORCH.Act("resume", "worker-b", "stalled resume item"),
        owner="operator",
        now=100,
        repo=str(repo),
        capacity_blocked=True,
    )
    assert resume["verb"] == "resume"
    assert resume["state"] == "operator_unavailable"
    moves = [{"verb": "RESUME", "lane": "worker-b"}, {"verb": "YIELD", "lane": "worker-c"}]

    before = dict(resume)
    projected = _allowed_resume_moves(moves, [resume], advisory_lanes={"worker-c"})

    assert projected == [{"verb": "YIELD", "lane": "worker-c"}]
    assert len(projected) == 1
    assert projected[0]["verb"] == "YIELD"
    assert projected[0]["lane"] == "worker-c"
    assert all(row["verb"] != "park" for row in projected), (
        "advisory must not create executable parking"
    )
    assert "next_call" not in projected[0]
    assert resume == before


def test_adoptable_overload_survives_unrelated_resume_in_final_stream(repo, cfg, monkeypatch):
    from types import SimpleNamespace

    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_projection as projection
    from ddflow.services import orchestrator as ORCH
    from ddflow.services.dispatch.plan import Move

    move = Move("YIELD", "worker-c", "over the parallel limit")
    resume = ORCH.action_row(
        cfg,
        ORCH.Act("resume", "worker-b", "stalled resume item"),
        owner="operator",
        now=100,
        repo=str(repo),
        capacity_blocked=True,
    )
    read = SimpleNamespace(
        cfg=cfg,
        me="controller",
        repo=repo,
        moves=[move],
        move_rows=[vars(move)],
        monitored_rows=[resume],
        remaining={},
        ledger=[],
        events=[],
        launch_remaining=1,
    )
    monkeypatch.setattr(
        projection, "_owners", lambda _r: ({"worker-c": "adoptable:unowned"}, {}, {})
    )
    monkeypatch.setattr(projection, "_launches", lambda *a, **kw: {})
    stream = projection._stream(read)
    api._legacy_mode_projection(read, stream)

    assert read.advisory_lanes == {"worker-c"}
    assert not any(action["verb"] == "park" for action in stream["actions"])
    assert any(action["verb"] == "resume" for action in stream["actions"])
    assert read.move_rows == [vars(move)]


def test_stop_after_audit_never_returns_launch_or_a_second_audit(repo, monkeypatch):
    from conftest import run_cli

    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog
    from ddflow.services.dispatch import actions as ACT

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    real_audit_tick = api._audit_tick
    marker = ACT.stop_path(repo)

    def stop_after_audit(read, stream):
        result = real_audit_tick(read, stream)
        assert result is True
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("stopped after audit finalization\n", encoding="utf-8")
        return result

    monkeypatch.setattr(api, "_audit_tick", stop_after_audit)
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    second = api.dispatch(repo, agent="controller", mode="tick", briefs=False)

    for result in (first, second):
        assert result.exit == 3 and result.data["state"] == "killed"
        assert result.data["starts"] == [] and result.data["moves"] == []
        assert result.data["chains"]["chains"] == []
        assert not any(
            action["verb"] in {"refill", "recover", "resume"} for action in result.data["actions"]
        )
    audits = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    assert len(audits) == 1
    assert len(audits[0].data["fingerprint"]) == 24
    assert audits[0].id == audits[0].compute_id()


@pytest.mark.parametrize("kind, action_verb", [("NUDGE", "wait"), ("YIELD", "park")])
def test_legacy_moves_follow_only_their_admitted_lane(repo, cfg, kind, action_verb):
    from ddflow.api import dispatch_projection as projection
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.services.dispatch.plan import Move

    cfg.dispatch.actions_max = 1
    cfg.dispatch.act = {**cfg.dispatch.act, "wait": "auto", "park": "auto"}
    lanes = ("lane-a", "lane-b")
    rows = [Move(kind, lane) for lane in lanes]
    legacy = [vars(row) for row in rows]
    actions = contract(
        cfg,
        [],
        rest=Rest(
            moves=rows,
            lanes={lane: {"item": lane.upper(), "owner": "controller"} for lane in lanes},
            owners=dict.fromkeys(lanes, "controller"),
        ),
        controller="controller",
    )["actions"]

    assert len(actions) == 1 and actions[0]["verb"] == action_verb
    assert actions[0]["mode"] == "auto"
    assert projection._allowed_resume_moves(legacy, actions, cfg.dispatch.act) == [legacy[0]]


def test_malformed_pause_update_returns_bounded_unavailability(repo):
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_pause as pause_api

    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "fixture"})
    checkpoint = api._verified_pause_checkpoint(log, lambda: api._rebuild_index(log))
    assert checkpoint is not None and checkpoint["paused"] is False
    log.append("dispatch.paused", "dispatch", {"paused": "not-a-boolean"})

    def rejected_begin(*_args):
        raise AssertionError("malformed pause evidence reached reservation")

    tools = {
        "newer_pause": pause_api._newer_pause_flag,
        "begin_locked": rejected_begin,
    }
    result = pause_api._bounded_tick_attempt(
        SimpleNamespace(repo=repo, log=log),
        {"_pause_checkpoint": checkpoint},
        False,
        "reserve",
        tools,
    )

    assert result is None
    assert api._pause_state(log) is None


def test_cold_rebuild_preserves_unbound_done_when_pending_is_restored(repo):
    from dataclasses import asdict

    from ddflow.api import dispatch as api

    fingerprint = "b" * 24
    tick_id = f"tick:{fingerprint}"
    log = EventLog(repo, "controller")
    pending, done = api._tick_paths(repo, fingerprint)
    log.append(
        "dispatch.acted",
        "dispatch",
        {"fingerprint": fingerprint, "tick_id": tick_id, "controller": "controller"},
    )
    assert api._rebuild_index(log) is False
    assert api.FS.read_json(done)["reservation_digest"] is None

    restored = {
        "fingerprint": fingerprint,
        "tick_id": tick_id,
        "reservation_id": "restored-after-audit",
        "reservation": asdict(api._resident(log)),
    }
    api.FS.atomic_write(pending, json.dumps(restored))

    assert api._rebuild_index(log) is False
    assert api.FS.read_json(pending) == restored
    assert api.FS.read_json(done)["reservation_digest"] is None
    stream = {"fingerprint": fingerprint, "tick_id": tick_id}
    assert api._complete_marker(log, stream, done, pending) is False
    assert api.FS.read_json(pending) == restored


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
    original_history = EventLog.read_verified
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
    monkeypatch.setattr(EventLog, "read_verified", measured("history", original_history))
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
    real_proof = dispatch_api._make_pause_proof
    done = threading.Event()
    errors = []
    rebuild_marks = []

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

    def contend_after_history(reader, marks):
        proof = real_proof(reader, marks)
        if reader is log:
            rebuild_marks.append(marks)
        if reader is log and len(rebuild_marks) == 1:
            writer.start()
            # The reader now holds a snapshot taken before the writer's pause event.
            assert done.wait(timeout=5), "pause writer did not finish outside the publish lock"
        return proof

    monkeypatch.setattr(dispatch_api, "_make_pause_proof", contend_after_history)
    assert dispatch_api._rebuild_index(log) is True
    writer.join(timeout=5)
    assert not writer.is_alive(), f"pause writer did not finish: {errors}"
    assert errors == [], errors
    assert len(rebuild_marks) == 2 and rebuild_marks[0] != rebuild_marks[1]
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


def test_cold_rebuild_rejects_same_mark_content_substitution(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.api import dispatch_pause as pause_api

    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    original_transaction = EventLog.transaction
    original_tokens = pause_api._pause_file_tokens
    observations = []

    def observed_tokens(event_log, marks):
        tokens = original_tokens(event_log, marks)
        observations.append(tokens)
        return tokens

    def transaction(reader):
        original = reader.shard.read_bytes()
        if b'"paused":false' in original:
            replaced = original.replace(b'"paused":false', b'"paused":true ')
        elif b'"paused":true ' in original:
            replaced = original.replace(b'"paused":true ', b'"paused":false')
        elif b'"paused": false' in original:
            replaced = original.replace(b'"paused": false', b'"paused": true ')
        else:
            replaced = original.replace(b'"paused": true ', b'"paused": false')
        assert replaced != original
        assert len(replaced) == len(original)
        reader.shard.write_bytes(replaced)
        return original_transaction(reader)

    monkeypatch.setattr(EventLog, "transaction", transaction)
    monkeypatch.setattr(pause_api, "_pause_file_tokens", observed_tokens)

    result = dispatch_api._rebuild_index(log)
    assert result is None, observations
    assert len(observations) == 4
    # Initial and in-transaction identities differ on both bounded attempts.
    assert all(
        before != after for before, after in zip(observations[::2], observations[1::2], strict=True)
    )
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()


def test_dispatch_regression_files_stay_within_the_size_limit():
    """B9035dda3ba: the dispatch regressions were split by responsibility; keep each one small."""
    limit = 30000
    files = sorted(Path(__file__).parent.glob("test_dispatch*.py"))

    assert files
    assert {f.name: f.stat().st_size for f in files if f.stat().st_size > limit} == {}
