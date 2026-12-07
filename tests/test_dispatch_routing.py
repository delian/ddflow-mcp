"""Bounded routing identity, operator-text and admission regressions."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_dispatch_launch import fake  # noqa: F401 - fixture registration


def test_unchanged_cursor_accounts_for_all_omitted_actions(repo, cfg, monkeypatch):
    from ddflow.api import dispatch as api

    stream = {
        "fingerprint": "0123456789abcdef01234567",
        "state": "working",
        "actions": [{"verb": "resume", "id": "resume:lane:ITEM"}],
        "actions_total": 1,
        "actions_omitted": 0,
        "peers": [],
    }
    monkeypatch.setattr(api, "_stream", lambda _read: stream)
    monkeypatch.setattr(api, "_bounded_result_view", lambda _read, data: data)
    monkeypatch.setattr(api, "_requires_audit", lambda *_: False)
    read = SimpleNamespace(move_rows=[], monitor_dirty=False, events=[], cfg=cfg)

    result = api._dispatch_result(read, stream["fingerprint"])

    assert result.data["unchanged"] is True
    assert result.data["actions"] == []
    assert result.data["actions_omitted"] == result.data["actions_total"] == 1


def test_missing_pause_proof_cannot_publish_done(repo, monkeypatch):
    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "controller")
    monkeypatch.setattr(api, "_audit_is_proven", lambda *_: True)
    fingerprint = "0123456789abcdef01234567"
    done = repo / ".ddflow/local/dispatch-state-v1" / "done.json"
    outcome = api._complete_marker_locked(
        log,
        {"fingerprint": fingerprint, "tick_id": "tick-1"},
        done,
        checkpoint=None,
    )

    assert outcome is False
    assert not done.exists()


def test_completion_failure_never_appends_a_second_audit(repo, monkeypatch, tmp_path):
    from test_lane_owner_epoch import _controller

    from ddflow.adapters import proc as PROC
    from ddflow.api import dispatch as api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    _controller(monkeypatch, tmp_path, "audit-retryer", PROC.current_pid())
    log = EventLog(repo, "controller")
    stream = {
        "fingerprint": "0123456789abcdef01234567",
        "tick_id": "tick-1",
        "state": "working",
        "actions": [{"verb": "wait"}],
    }
    read = SimpleNamespace(repo=repo, me="controller", log=log, events=[], cfg=Config.load(repo))
    monkeypatch.setattr(api, "_refresh_pause_projection", lambda *_: False)
    monkeypatch.setattr(api, "_begin_tick", lambda *_: "reserve")
    monkeypatch.setattr(api, "_complete_marker", lambda *_: False)
    assert api._audit_tick_inner(read, stream) is False
    api._audit_tick_inner(read, stream)
    events = log.read_all()
    assert len([event for event in events if event.kind == "dispatch.acted"]) == 1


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
    assert not contract(disabled=True, paused=False)["actions"]


@pytest.mark.parametrize("cold", [False, True])
def test_stale_audit_id_cannot_dedupe_or_recover_tick(repo, cold):
    from conftest import run_cli

    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog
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


def test_stale_completed_candidate_does_not_starve_verification(repo, cfg, monkeypatch):
    from datetime import UTC, datetime

    from ddflow.api import dispatch_projection as projection
    from ddflow.core.events import Event
    from ddflow.core.model import Item, State

    cfg.dispatch.actions_max = 1
    cfg.dispatch.verify_window_s = 900
    a, b = Item("A", "task", state="done"), Item("B", "task", state="done")
    events = [
        Event(kind="item.completed", subject="B", ts=datetime.fromtimestamp(98, UTC).isoformat()),
        Event(kind="item.completed", subject="A", ts=datetime.fromtimestamp(101, UTC).isoformat()),
    ]
    read = SimpleNamespace(
        repo=repo,
        cfg=cfg,
        events=events,
        st=State(items={"A": a, "B": b}),
        scope_ids=None,
        now=102,
        me="controller",
    )
    monkeypatch.setattr(
        projection.VERIFY,
        "check",
        lambda *_args: SimpleNamespace(
            completed=bool(_args[-1] == "B"),
            verdict="verified",
            as_data=lambda: {"verdict": "verified"},
        ),
    )

    rows = projection._verification_rows(read)

    assert [row["item"] for row in rows] == ["B"]


def test_mixed_launch_and_pause_never_calls_backend(repo, monkeypatch):
    from ddflow.api import dispatch_launch

    def unexpected(*args, **kwargs):
        raise AssertionError("mixed drain and launch reached the lane backend")

    monkeypatch.setattr(dispatch_launch, "launch", unexpected)
    outcome = dispatch_launch.route(repo, launch_it=True, pause=True)

    assert outcome.exit == 3
    assert outcome.kind == "dispatch"
    assert "cannot also set --pause or --resume" in outcome.reason
    assert not (repo / ".ddflow" / "events" / "controller.jsonl").exists()

    from conftest import run_cli

    code, out, error = run_cli(repo, "dispatch", "--launch", "--resume")
    assert (code, out) == (3, "")
    assert "cannot also set --pause or --resume" in error

    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "dispatch", "launch": True, "resume": True},
            },
        }
    )
    assert "cannot also set --pause or --resume" in response["result"]["content"][0]["text"]


@pytest.mark.parametrize("kind", ["paused", "hard_stop"])
def test_late_pause_or_hard_stop_skips_remaining_backend_starts(repo, monkeypatch, kind):
    from ddflow.api import dispatch_launch
    from ddflow.core import outcome as O

    monkeypatch.setattr(dispatch_launch, "_config_refusal", lambda _repo: "")
    monkeypatch.setattr(dispatch_launch, "_fresh_template_refusal", lambda *_: "")
    paused = {"value": False}
    monkeypatch.setattr(dispatch_launch, "_verified_pause_state", lambda _log: paused["value"])
    calls = []

    def backend(_name, _verb, _repo, **kwargs):
        calls.append(kwargs["item"])
        if kind == "paused":
            paused["value"] = True
        else:
            stop = repo / ".ddflow/local/dispatch.stop"
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.write_text("operator stopped\n")
        return O.ok("backend", lane="lane-one")

    monkeypatch.setattr(dispatch_launch.BE, "call", backend)
    rows = [{"item": "FIRST", "agent": "worker"}, {"item": "LATER", "agent": "worker"}]
    started, skipped = dispatch_launch._run_rows(
        repo, "local", rows, "controller", repo / ".ddflow/local/dispatch.kill"
    )

    assert calls == ["FIRST"]
    assert started == [
        {"item": "FIRST", "template": "worker", "backend": "local", "lane": "lane-one"}
    ]
    assert skipped[0]["item"] == "LATER"
    expected = "hard-stop" if kind == "hard_stop" else "paused"
    assert expected in skipped[0]["why"]


def test_fresh_launch_initializes_checkpoint_and_starts(repo, fake):  # noqa: F811 - pytest fixture reuse
    from conftest import run_cli
    from test_dispatch_launch import _arm

    from ddflow.api import dispatch_launch

    run_cli(repo, "init")
    _arm(repo)
    assert not (repo / ".ddflow/local/dispatch-state-v1/paused.json").exists()
    outcome = dispatch_launch.launch(repo, backend="fakeback")

    assert outcome.exit == 0, outcome.reason
    assert fake.started == [("tpl", "T0"), ("tpl", "T1"), ("tpl", "T2")]
    proof = repo / ".ddflow/local/dispatch-state-v1/paused.json"
    assert proof.exists()
    assert '"paused": false' in proof.read_text()


def test_no_parsed_cache_pauses_resumes_and_audits_once(repo):
    from conftest import run_cli

    from ddflow.api.dispatch import dispatch
    from ddflow.infra.log import EventLog

    code, out, error = run_cli(repo, "config", "log.reuse_parsed", "false")
    assert code == 0, out + error
    assert dispatch(repo, pause=True, agent="controller", briefs=False).exit == 0
    assert dispatch(repo, pause=False, agent="controller", briefs=False).exit == 0
    result = dispatch(repo, mode="tick", agent="controller", briefs=False)
    assert result.exit == 0
    events = EventLog(repo).read_all()
    pauses = [event.data["paused"] for event in events if event.kind == "dispatch.paused"]
    audits = [event for event in events if event.kind == "dispatch.acted"]
    assert pauses == [True, False]
    assert len(audits) == 1
    assert audits[0].data["fingerprint"] == result.data["fingerprint"]


def test_absent_launch_history_still_routes_zero_allowance(repo, cfg):
    from ddflow.services.dispatch.actions import Rest, contract, mechanical_action

    cfg.dispatch.actions_max = 1
    cfg.dispatch.launches_per_h = 0
    cfg.dispatch.act = {**cfg.dispatch.act, "refill": "auto"}
    refill = mechanical_action(cfg, "refill", item="READY", repo=repo)
    result = contract(cfg, [refill], rest=Rest(), controller="controller", repo=repo)

    routed = [action for action in result["actions"] if action["verb"] == "refill"]
    assert len(routed) == 1, result
    assert routed[0]["state"] == "waiting_operator"
    expected_cli = f"ddflow claim READY --agent controller --repo {repo}"
    assert routed[0]["next_call"] == {
        "cli": expected_cli,
        "mcp": {
            "tool": "ddflow_claim",
            "arguments": {"id": "READY", "as_agent": "controller"},
        },
    }
    assert expected_cli in routed[0]["question"]


def test_monitor_resume_auto_off_stays_operator_visible(repo):
    from conftest import run_cli, write_config

    from ddflow.api.dispatch import dispatch
    from ddflow.infra.log import EventLog

    run_cli(repo, "task", "add", "WORK", "--title", "paused work")
    EventLog(repo, "controller").append("item.paused", "WORK", {"holder": "controller"})
    error, _ = write_config(repo, [("lanes.auto_resume", "off")], local=True)
    assert not error

    result = dispatch(repo, agent="controller", briefs=False)
    assert result.exit == 0
    resumes = [action for action in result.data["actions"] if action["verb"] == "resume"]
    assert len(resumes) == 1, result.data
    action = resumes[0]
    assert action["mode"] == "ask"
    assert action["state"] == "waiting_operator"
    assert action["blocker"]["kind"] == "auto_resume_off"
    assert action["next_call"] == {
        "cli": f"ddflow dispatch --item WORK --agent controller --repo {repo}",
        "mcp": {
            "tool": "ddflow_dispatch",
            "arguments": {"item": "WORK", "as_agent": "controller"},
        },
    }


def test_non_object_markers_and_empty_pause_defaults_are_safe(repo):
    from ddflow.api import dispatch as api
    from ddflow.api.dispatch_reservation import _pending_document, _pending_process
    from ddflow.core.events import Event
    from ddflow.infra import fsio
    from ddflow.infra.log import EventLog
    from ddflow.services.dispatch.actions import is_paused

    path = repo / "marker.json"
    log = EventLog(repo, "controller")
    for value in ("[]", "42", '"foreign"'):
        fsio.atomic_write(path, value)
        assert _pending_document(path)[0] is None
        assert _pending_process(log, path, api._resident(log))[0] == "unknown"
    assert is_paused([]) is False
    assert api._pause_transition(
        [
            Event(
                kind="dispatch.acted",
                subject="dispatch",
                agent="controller",
                ts="2026-12-07T00:00:00+00:00",
                data={},
            )
        ]
    ) == {"absent": True, "paused": False}


def test_proof_wait_fingerprint_and_resume_budget_are_bounded(repo, cfg):
    from ddflow.api.dispatch_reservation import _proof_wait_stream
    from ddflow.services.dispatch.actions import Rest, fingerprint, mechanical_action
    from ddflow.services.dispatch.actions_common import _resume_policy

    cfg.dispatch.resume_per_lane_h = 0
    result = _proof_wait_stream(cfg, "controller", repo, reason="checkpoint unavailable")
    assert result["state"] == "blocked"
    assert result["fingerprint"] == fingerprint(
        result["actions"], result["peers"], "blocked", result["caps"]
    )
    assert result["tick_id"] == f"tick:{result['fingerprint']}"
    cursor = _proof_wait_stream(
        cfg, "controller", repo, reason="checkpoint unavailable", since=result["fingerprint"]
    )
    assert cursor["unchanged"] is True
    assert cursor["actions"] == []

    action = mechanical_action(cfg, "resume", item="WORK", why="paused work")
    rest = Rest(resumes_remaining={"WORK": 0}, next_in_s=60)
    resumed = _resume_policy(cfg, rest, action)
    assert isinstance(resumed, dict)
    assert resumed["mode"] == "ask"
    assert resumed["owner"] == "operator"
    assert resumed["blocker"]["kind"] == "resume_budget"
    assert resumed["next_call"] == action["next_call"]


def test_large_controller_audit_is_single_use_and_provable(repo, monkeypatch, tmp_path):
    from test_lane_owner_epoch import _controller

    from ddflow.adapters import proc as PROC
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_pause
    from ddflow.infra.log import EventLog

    _controller(monkeypatch, tmp_path, "audit-reserver", PROC.current_pid())
    initial = api.dispatch(repo, briefs=False, agent="controller")
    assert initial.exit == 0
    fingerprint = initial.data["fingerprint"]
    log = EventLog(repo, "controller")
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
    assert api._begin_tick(log, stream) == "reserve"
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": f"operator-{'x' * 5000}",
            "state": initial.data["state"],
            "actions": len(initial.data["actions"]),
        },
    )

    token_pairs = []
    original_tokens = dispatch_pause._pause_file_tokens

    def observed_tokens(event_log, marks):
        token = original_tokens(event_log, marks)
        token_pairs.append(token)
        return token

    monkeypatch.setattr(dispatch_pause, "_pause_file_tokens", observed_tokens)
    rebuild_calls = []
    original_rebuild = dispatch_pause._rebuild_marker_index

    def observed_rebuild(log, tools, expected_fingerprint=None):
        result = original_rebuild(log, tools, expected_fingerprint)
        rebuild_calls.append((expected_fingerprint, tools, result))
        return result

    monkeypatch.setattr(dispatch_pause, "_rebuild_marker_index", observed_rebuild)
    result = api.dispatch(repo, mode="tick", agent="controller", briefs=False)
    assert result.exit == 0, (result.reason, rebuild_calls)
    assert result.data["fingerprint"] == fingerprint
    locator = api._audit_locations(log)[fingerprint]
    assert locator["bytes"] > api._PENDING_MAX_BYTES
    assert api._audit_is_proven(log, fingerprint, locator)

    monkeypatch.setattr(dispatch_pause, "_pause_file_tokens", observed_tokens)
    cursor = api.dispatch(repo, mode="tick", agent="controller", briefs=False, since=fingerprint)
    assert cursor.exit == 0, (cursor.reason, token_pairs)
    assert cursor.data["unchanged"] is True
    assert cursor.data["actions"] == []
    assert cursor.data["fingerprint"] == fingerprint
    log = EventLog(repo, "controller")
    audits = [
        event
        for event in log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
    ]
    assert len(audits) == 1, audits
    done = api._tick_paths(repo, fingerprint)[1]
    assert done.exists()


def test_unterminated_audit_history_blocks_until_newline_restored(repo):
    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog

    EventLog(repo, "controller").append(
        "dispatch.paused", "dispatch", {"paused": True, "controller": "controller"}
    )
    log = EventLog(repo, "controller")
    original = log.shard.read_bytes()
    assert original.endswith(b"\n")
    assert api._rebuild_index(log) is True
    log.shard.write_bytes(original[:-1])
    assert api._rebuild_index(log) is None
    assert log.skipped_lines == 1

    log.shard.write_bytes(original)
    assert api._rebuild_index(log) is True


def test_unicode_separator_bytes_stay_inside_audit_frames(repo):
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_pause
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "controller")
    states = ["prefix\u0085suffix", "prefix\u2028suffix", "prefix\u2029suffix"]
    for index, state in enumerate(states):
        fingerprint = chr(ord("a") + index) * 24
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "controller": "controller",
                "state": state,
                "actions": 0,
            },
        )
        assert api._audit_is_proven(log, fingerprint, api._audit_locations(log)[fingerprint])

    events = dispatch_pause._appended_events(log.shard, 0, log.shard.stat().st_size)
    assert events is not None
    seen_states = [event.data["state"] for event in events if event.kind == "dispatch.acted"]
    assert seen_states == states


def test_pause_only_refresh_does_not_replay_history_files(repo, monkeypatch):
    from contextlib import contextmanager

    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_pause as pause
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "controller")
    for index in range(3):
        fingerprint = str(index) * 24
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

    writes = []
    lock_depth = 0
    transaction_index = 0
    original_write = pause.FS.atomic_write
    original_transaction = EventLog.transaction

    @contextmanager
    def timed_transaction(event_log):
        nonlocal lock_depth, transaction_index
        lock_depth += 1
        transaction_index += 1
        try:
            with original_transaction(event_log):
                yield
        finally:
            lock_depth -= 1

    def observed_write(path, content):
        writes.append((path.name, transaction_index) if lock_depth > 0 else (path.name, 0))
        return original_write(path, content)

    monkeypatch.setattr(EventLog, "transaction", timed_transaction)
    monkeypatch.setattr(pause.FS, "atomic_write", observed_write)
    assert api._rebuild_index(log) is False
    inside_lock = [(name, index) for name, index in writes if index > 0]
    groups = {}
    for name, index in inside_lock:
        groups.setdefault(index, []).append(name)
    assert all(len(items) <= 3 for items in groups.values()), groups
    assert all(
        name in {"paused.json", "ready.json"} or name.endswith(".json") for name, _ in inside_lock
    )


def test_conflicting_pause_flags_are_rejected_without_mcp_pause(repo):
    import json

    from conftest import run_cli

    from ddflow.infra.log import EventLog
    from ddflow.surfaces.mcp import Server

    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "dispatch", "--pause", "--resume", agent="controller")
    assert code == 3
    assert "Choose either pause or resume" in out + err
    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_view", "arguments": {"action": "dispatch"}},
        }
    )
    assert json.loads(response["result"]["content"][0]["text"])["state"] != "paused"
    assert not [event for event in EventLog(repo).read_all() if event.kind == "dispatch.paused"]


def test_valid_large_shard_bootstrap_never_hashes_under_lock(repo, monkeypatch):
    from contextlib import contextmanager

    from ddflow.adapters import fs_structures
    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "controller")
    log.append("session.note", "worker", {"note": "x" * ((1 << 20) + 4096)})
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "controller"})
    original_transaction = EventLog.transaction
    original_hash = fs_structures.digest_regular_file_nofollow
    lock_depth = 0

    @contextmanager
    def timed_transaction(event_log):
        nonlocal lock_depth
        lock_depth += 1
        try:
            with original_transaction(event_log):
                yield
        finally:
            lock_depth -= 1

    def unexpected_hash(*args, **kwargs):
        if lock_depth:
            raise AssertionError("large shard must not be hashed under the append lock")
        return original_hash(*args, **kwargs)

    monkeypatch.setattr(EventLog, "transaction", timed_transaction)
    monkeypatch.setattr(fs_structures, "digest_regular_file_nofollow", unexpected_hash)
    assert api._rebuild_index(log) is True
    resumed = api.dispatch(repo, pause=False, agent="controller", briefs=False)
    assert resumed.exit == 0, resumed.reason
    assert resumed.data["state"] != "paused"
    tick = api.dispatch(repo, mode="tick", agent="controller", briefs=False)
    assert tick.exit == 0, tick.reason
    cursor = api.dispatch(
        repo,
        mode="tick",
        agent="controller",
        briefs=False,
        since=tick.data["fingerprint"],
    )
    assert cursor.exit == 0
    assert cursor.data["unchanged"] is True
    assert cursor.data["actions"] == []


def test_missing_legacy_transition_cannot_authorize_pause(repo):
    from ddflow.api import dispatch as api
    from ddflow.infra.log import EventLog

    log = EventLog(repo, "controller")
    with pytest.raises(ValueError, match="winning pause transition"):
        api._write_pause(
            repo,
            log,
            False,
            "controller",
            checkpoint={"paused": False, "current_mark": []},
        )


def test_verify_dedupe_applies_after_window(repo, cfg, monkeypatch):
    from datetime import UTC, datetime

    from ddflow.api import dispatch_projection as projection
    from ddflow.core.events import Event
    from ddflow.core.model import Item, State

    cfg.dispatch.actions_max = 1
    cfg.dispatch.verify_window_s = 10
    item = Item("X", "task", state="done")
    read = SimpleNamespace(
        repo=repo,
        cfg=cfg,
        events=[
            Event(
                kind="item.completed",
                subject="X",
                agent="worker",
                ts=datetime.fromtimestamp(95, UTC).isoformat(),
                data={},
            ),
            Event(
                kind="item.completed",
                subject="X",
                agent="worker",
                ts=datetime.fromtimestamp(1, UTC).isoformat(),
                data={},
            ),
        ],
        st=State(items={"X": item}),
        scope_ids=None,
        now=100,
        me="controller",
    )
    monkeypatch.setattr(
        projection.VERIFY,
        "check",
        lambda *_: SimpleNamespace(
            completed=True, verdict="verified", as_data=lambda: {"ok": True}
        ),
    )
    rows = projection._verification_rows(read)
    assert [row["item"] for row in rows] == ["X"]


def test_unterminated_tail_does_not_hide_completed_audit(repo):
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_pause
    from ddflow.infra.log import EventLog

    fingerprint = "a" * 24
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
    log.shard.write_bytes(log.shard.read_bytes() + b'{"kind":"session.note"}')

    assert fingerprint in api._audit_locations(log)
    events = dispatch_pause._appended_events(log.shard, 0, log.shard.stat().st_size)
    assert events is None


def test_tail_read_failure_does_not_hide_later_shards(repo, monkeypatch):
    from ddflow.infra import fsio
    from ddflow.infra.log import EventLog

    one = EventLog(repo, "first")
    one.append("session.note", "first", {"note": "value"})
    other = EventLog(repo, "second")
    other.append("session.note", "second", {"note": "value"})
    other.shard.write_bytes(other.shard.read_bytes()[:-1])
    calls = []
    original = fsio.read_tail_nofollow

    def flaky_tail(path, limit):
        calls.append(path.name)
        if len(calls) == 1:
            one.shard.unlink()
            raise FileNotFoundError(str(path))
        return original(path, limit)

    monkeypatch.setattr(fsio, "read_tail_nofollow", flaky_tail)
    _events, marks, _digests = one.read_verified(snapshot=False)
    assert one.skipped_lines == 2
    assert "second.jsonl" in [mark[0] for mark in marks]
    assert not one.shard.exists()
    assert len(calls) == 2


def test_operator_routes_are_unique_shell_quoted_and_admission_safe(cfg):
    import shlex

    from ddflow.api.dispatch_admission import _at_conflict
    from ddflow.api.dispatch_reservation import _configured_wait
    from ddflow.core.model import Item, State
    from ddflow.services.dispatch.actions import _adopt_resume, _launch_budget_row, _zero_cap

    tokens = ["ddflow", "claim", "item 'é-\N{ROCKET}", "--repo", "/tmp/a root"]
    configured = SimpleNamespace(act={"wait": "auto"}, actions_max=0, next_check_s=60)
    action = {
        "verb": "refill",
        "lane": "lane",
        "item": "ITEM",
        "state": "actionable",
        "next_call": {"cli": tokens},
    }
    exact = shlex.join(tokens)
    assert _launch_budget_row(action, 0)["question"].endswith(exact)
    assert _zero_cap(action)["question"].endswith(f"{exact}. dispatch.actions_max is zero.")
    assert _configured_wait(
        configured, "controller", action, kind="launch_budget", why="wait", instruction="Start"
    )["question"].endswith(exact)
    already_rendered = "ddflow claim ITEM --repo '/tmp/a root'"
    assert _configured_wait(
        configured,
        "controller",
        {**action, "next_call": {"cli": already_rendered}},
        kind="launch_budget",
        why="wait",
        instruction="Start",
    )["question"].endswith(already_rendered)

    ordinary = {"id": "resume:lane:ITEM", "verb": "resume"}
    adoption = _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=7)
    later = _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=8)
    assert len({ordinary["id"], adoption["id"], later["id"]}) == 3
    assert (
        adoption["id"]
        == _adopt_resume(cfg, "lane", "ITEM", "controller", None, "renew", epoch=7)["id"]
    )

    item = Item("REAL", "task", globs=["src/scope.py"])
    assert (
        _at_conflict(State(items={item.id: item}), cfg, item, "controller", {}, [None], "fill")
        is False
    )


def test_launch_allowance_charges_old_acquisition_once_inside_window(cfg):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    old = 1_000.0
    cfg.dispatch.launches_per_h = 1
    events = [
        Event(
            kind="lease.acquired",
            subject="WORK",
            agent="lane",
            ts=datetime.fromtimestamp(old, UTC).isoformat(),
            data={"item": "WORK", "instance": "lane", "claim": "old"},
        )
    ]

    # Each call derives allowance afresh from events and its independently supplied clock.
    # An out-of-window claim costs none and cannot leave suppression state across polls.
    assert remaining_launches(events, cfg, old + 3601) == 1
    assert remaining_launches(events, cfg, old + 1800) == 0
    assert remaining_launches(events, cfg, old + 3601) == 1


def test_adoptable_yield_stays_advisory_without_park_execution(cfg):
    from ddflow.api.dispatch_projection import _allowed_resume_moves
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.services.dispatch.plan import Move

    move = Move("YIELD", "adoptable-lane", "over the parallel limit")
    nudge = Move("NUDGE", "waiting-lane", "stalled work")
    owners = {move.lane: "adoptable:unowned", nudge.lane: "adoptable:unowned"}
    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[move, nudge],
            lanes={move.lane: {"item": "SHARED"}, nudge.lane: {"item": "WAITING"}},
            owners=owners,
        ),
        controller="controller",
    )

    assert not [action for action in out["actions"] if action["verb"] == "park"]
    assert out["peers"] == []
    assert _allowed_resume_moves([vars(move), vars(nudge)], out["actions"]) == [
        vars(move),
        vars(nudge),
    ]
    assert (
        _allowed_resume_moves(
            [vars(move), vars(nudge)],
            [{"verb": "wait", "mode": "off"}, {"verb": "park", "mode": "off"}],
        )
        == []
    )
