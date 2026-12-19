"""Regression coverage for tick/projection boundaries from independent review.

These probes exercise complete call paths or deterministic contract interleavings; no
fixture assumes that a truncated diff or a partially rendered helper is the full file.
"""

from __future__ import annotations

import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ddflow.adapters import digest as DG
from ddflow.api import dispatch as api
from ddflow.api import dispatch_pause as pause_api
from ddflow.api import dispatch_projection as projection
from ddflow.infra.log import EventLog


def test_legacy_three_argument_move_helper_keeps_its_compatibility_seam(repo, monkeypatch):
    calls = []

    def legacy_moves(moves, actions, modes=None):
        calls.append((moves, actions, modes))
        return moves

    read = SimpleNamespace(
        cfg=SimpleNamespace(dispatch=SimpleNamespace(act={"park": "off"})),
        move_rows=[{"verb": "YIELD", "lane": "lane-a"}],
        advisory_lanes={"lane-a"},
    )
    monkeypatch.setattr(api, "_allowed_resume_moves", legacy_moves)

    api._legacy_mode_projection(read, {"actions": []})

    assert read.move_rows == [{"verb": "YIELD", "lane": "lane-a"}]
    assert calls == [([{"verb": "YIELD", "lane": "lane-a"}], [], None)]


def test_legacy_audit_reads_authoritative_history_when_projection_is_absent(repo, monkeypatch):
    log = EventLog(repo, "controller")
    fingerprint = "0123456789abcdef01234567"
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": "tick-1",
            "controller": "controller",
            "state": "work",
            "actions": 1,
        },
    )
    read = SimpleNamespace(log=log, repo=repo, events=None)
    stream = {"fingerprint": fingerprint}
    recovered = []
    monkeypatch.setattr(
        api, "_recover_acted_tick", lambda *_: recovered.append(fingerprint) or True
    )
    before = len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"])

    assert api._audit_tick_inner(read, stream) is True
    assert recovered == [fingerprint]
    assert len([ev for ev in log.read_all() if ev.kind == "dispatch.acted"]) == before


def test_lane_only_resume_does_not_add_null_to_admitted_start_ids():
    actions = [
        {"state": "actionable", "verb": "resume", "item": None, "lane": "orphan"},
        {"state": "actionable", "verb": "fill", "item": "READY", "lane": "lane-a"},
    ]

    assert api._admitted_start_items(actions) == {"READY"}


def test_rebuild_returns_last_verified_publication_not_later_unpublished_state(repo, monkeypatch):
    log = SimpleNamespace(mark=0, transaction=nullcontext)
    event_pairs = iter(
        [
            ([{"paused": True}], {"digests": "proof-one"}),
            ([{"paused": False}], {"digests": "proof-two"}),
        ]
    )

    def read_verified(*, snapshot=False):
        events, proof = next(event_pairs)
        if len(proof) and proof["digests"] == "proof-two":
            # A writer appends after this outer iteration's preliminary shard mark,
            # so its newly read event cannot be published under the old token.
            log.mark = 2
        return events, proof, proof

    log.read_verified = read_verified
    published = []

    def publish(log_, events, marks, proof, selected, tools, expected_fingerprint):
        published.append(events[0]["paused"])
        if len(published) == 1:
            log_.mark = 1
        return events[0]["paused"]

    monkeypatch.setattr(pause_api, "_publish_rebuild", publish)
    monkeypatch.setattr(pause_api, "_shard_mark", lambda _log: _log.mark)
    monkeypatch.setattr(
        pause_api,
        "_pause_file_tokens",
        lambda _log, _marks: ("checkpoint-token",),
    )
    monkeypatch.setattr(pause_api.ACT, "is_paused", lambda events: events[0]["paused"])
    tools = {
        "audit_locations": lambda _log: {"fingerprint-1": "one", "fingerprint-2": "two"},
        "pause_proof": lambda _log, marks: {"digests": marks},
    }

    assert pause_api._rebuild_marker_index(log, tools) is True
    assert published == [True]


def test_unchanged_cursor_does_not_re_emit_chain_instructions(repo, monkeypatch):
    read = SimpleNamespace(
        repo=repo,
        cfg=SimpleNamespace(dispatch=SimpleNamespace(enabled=True)),
        events=[],
        mode="plan",
        monitor_dirty=False,
        me="controller",
        rows=[{"item": "A", "lane": "lane-a", "note": ""}],
        move_rows=[],
        lane_plan={"chains": [{"id": "chain-a", "items": ["A", "B"], "after": []}]},
        free=1,
        parallel=SimpleNamespace(limit=2),
    )
    stream = {"fingerprint": "cursor", "actions": [], "peers": [], "actions_total": 0}
    monkeypatch.setattr(api, "enabled", lambda _repo: True)
    monkeypatch.setattr(api, "_stream", lambda _r: stream)
    monkeypatch.setattr(api, "_legacy_mode_projection", lambda *_: None)
    monkeypatch.setattr(api, "_valid_cursor", lambda *_: True)
    monkeypatch.setattr(api, "_requires_audit", lambda *_: False)
    monkeypatch.setattr(api, "_stop_result", lambda *_: None)

    result = api._dispatch_result(read, "cursor")

    assert result.exit == 0 and result.data["unchanged"] is True
    assert result.data["starts"] == []
    assert result.data["chains"] == {"chains": []}
    assert "chain chain-a" not in result.data["text"]


def test_human_action_lines_render_argv_as_an_executable_command():
    argv = ["ddflow", "verify", "DONE", "--repo", "/tmp/project with space"]
    action = {
        "verb": "verify",
        "lane": "lane-a",
        "deadline_at": "-",
        "attempt_budget": 1,
        "owner": "controller",
        "mode": "ask",
        "next_call": {"cli": argv},
    }

    rendered = projection._render([], [], actions=[action])

    assert "ddflow verify DONE --repo '/tmp/project with space'" in rendered
    assert repr(argv) not in rendered


def test_retiring_reservation_cannot_delete_peers_newer_document(repo, monkeypatch):
    pending = repo / "reservation.pending"
    done = repo / "reservation.done"

    def write_version(label):
        binding = DG.content_digest(label.encode())
        pending.write_text(json.dumps({"reservation_id": label, "reservation_digest": binding}))

    write_version("old")
    old_digest = api._pending_document(pending)[1]
    log = EventLog(repo, "controller")
    peer_log = EventLog(repo, "peer")
    armed = threading.Event()
    replaced = threading.Event()
    errors = []

    def publish_newer_reservation():
        try:
            assert armed.wait(timeout=5)
            with peer_log.transaction():
                write_version("fresh")
                replaced.set()
        except Exception as error:  # pytest must join and surface the writer failure.
            errors.append(error)

    original_document = api._pending_document

    def inspect_window(path, **kwargs):
        if path == done:
            return {"reservation_digest": old_digest}, old_digest
        document = original_document(path, **kwargs)
        if path == pending and document[1] == old_digest:
            armed.set()
            # An unlocked completer lets the peer publish then wrongly deletes it.
            # The fixed completer serializes the writer with its bounded read-unlink.
            replaced.wait(timeout=5)
        return document

    monkeypatch.setattr(api, "_pending_document", inspect_window)
    writer = threading.Thread(target=publish_newer_reservation)
    try:
        writer.start()
        api._retire_bound_reservation(log, pending, done)
    finally:
        writer.join(timeout=5)

    assert not writer.is_alive() and not errors
    assert json.loads(pending.read_text())["reservation_id"] == "fresh"


def test_plan_fails_closed_on_unterminated_resume_then_recovers(repo):
    from _cli_helpers import run_cli

    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready work")
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "controller"})
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    healthy_bytes = log.shard.read_bytes()
    assert healthy_bytes.endswith(b"\n")

    healthy = api.dispatch(repo, agent="controller", mode="plan", briefs=False)
    work_verbs = {"refill", "recover", "resume"}
    assert healthy.exit == 0, healthy.reason
    assert any(action["verb"] in work_verbs for action in healthy.data["actions"])

    log.shard.write_bytes(healthy_bytes[:-1])
    torn = api.dispatch(repo, agent="controller", mode="plan", briefs=False)
    assert torn.exit == 2 and torn.data["state"] == "blocked"
    assert not any(action["verb"] in work_verbs for action in torn.data["actions"])
    assert not torn.data["starts"]

    log.shard.write_bytes(healthy_bytes)
    restored = api.dispatch(repo, agent="controller", mode="plan", briefs=False)
    assert restored.exit == 0, restored.reason
    assert [a["verb"] for a in restored.data["actions"]] == [
        a["verb"] for a in healthy.data["actions"]
    ]


@pytest.mark.parametrize("pause", [True, False])
def test_checkpoint_budget_false_is_reported_for_pause_and_resume(repo, pause):
    from ddflow.config import Config

    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": not pause})
    tools = dict(api._state_ports(log))
    initial_proof = tools["verified_pause"]
    proofs = 0

    def keep_previous_checkpoint(log_, rebuild):
        nonlocal proofs
        proofs += 1
        if proofs == 1:
            return initial_proof(log_, rebuild)
        # A bounded writer veto cannot prove the new requested state.
        return {"paused": not pause}

    tools["verified_pause"] = keep_previous_checkpoint
    tools["write_pause"] = lambda *args, **kwargs: False

    error = api._record_pause_flag(log, Config.load(repo), "controller", pause, tools)

    assert error == pause_api._BUDGET_ERROR, (pause, error)
    flags = [event for event in log.read_all() if event.kind == "dispatch.paused"]
    assert len(flags) == 2
    assert flags[-1].data["paused"] is pause


def test_resume_then_release_charges_only_the_following_fresh_claim(cfg):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    now = 10_000
    cfg.dispatch.launches_per_h = 2

    def event(kind, at, data=None):
        return Event(
            kind=kind,
            subject="WORK",
            agent="worker",
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
            data=data or {},
        )

    def remaining(resumer=""):
        owner = "worker"
        events = [
            event("lease.acquired", now - 200, {"holder": owner, "ttl_s": 600}),
            event("item.started", now - 199),
            event("lane.parked", now - 180, {"holder": owner}),
        ]
        resumed = events + ([event("lane.resumed", now - 170, {"by": resumer})] if resumer else [])
        released = [*resumed, event("lease.released", now - 160, {"holder": owner})]
        refilled = [
            *released,
            event("lease.acquired", now - 1, {"holder": owner, "ttl_s": 600}),
        ]
        return tuple(remaining_launches(part, cfg, now) for part in (resumed, released, refilled))

    assert remaining("worker") == (1, 1, 0), "one launch is used only at the following fresh claim"
    assert remaining() == (1, 1, 1), "unresumed parked work does not consume a refill"
    assert remaining("successor") == (1, 1, 0), (
        "an explicit successor resume keeps the same budget separation"
    )


@pytest.mark.parametrize(
    ("scan_limit", "calls_expected", "completed_expected"),
    [(2, ["X", "C"], []), (3, ["X", "C", "B"], ["B"]), (0, [], [])],
)
def test_verification_candidate_scan_is_bounded_but_tolerates_stale_reports(
    repo, cfg, monkeypatch, scan_limit, calls_expected, completed_expected
):
    from datetime import UTC, datetime

    from ddflow.api import dispatch_projection as projection
    from ddflow.core.events import Event
    from ddflow.core.model import Item, State

    cfg.dispatch.actions_max = 1
    cfg.dispatch.verify_window_s = 900
    cfg.dispatch.verify_scan_limit = scan_limit

    def event(subject, at):
        return Event(
            kind="item.completed",
            subject=subject,
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
        )

    read = SimpleNamespace(
        repo=repo,
        cfg=cfg,
        events=[event("A", 98), event("B", 99), event("C", 100), event("X", 101)],
        st=State(items={name: Item(name, "task", state="done") for name in "ABCX"}),
        scope_ids=None,
        now=102,
        me="controller",
    )
    calls = []

    def check(_repo, _cfg, _st, _events, subject, *_args, **_kwargs):
        calls.append(subject)
        return SimpleNamespace(
            completed=subject == "B", verdict="verified", as_data=lambda: {"ok": True}
        )

    monkeypatch.setattr(projection.VERIFY, "check", check)

    rows = projection._verification_rows(read)

    assert calls == calls_expected
    assert [row["item"] for row in rows] == completed_expected


def test_verification_scan_limit_has_a_safe_default(cfg):
    assert cfg.dispatch.verify_scan_limit == 32


def test_disabled_resume_has_no_instruction_but_auto_resume_off_keeps_ask():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "docs/ddflow/dispatch-actions.md").read_text(
        encoding="utf-8"
    )
    assert "`dispatch.act.resume=off` omits and counts the resume action" in text
    assert "`lanes.auto_resume=off`" in text
    assert "ask-mode resumption" in text
    assert "`resume` verb keeps its non-executing operator instruction" not in text


def test_expired_handoff_reemits_once_then_deduplicates(repo, monkeypatch):
    from test_dispatch_lifecycle import _steering_fixture

    from ddflow.api import dispatch as api

    _steering_fixture(repo, monkeypatch, "mine", "auto")
    monkeypatch.setattr(api.ORCH, "remaining_resume_attempts", lambda *_: {"PAUSED": 1})
    monitored = api.ORCH.action_row(
        api._load(repo)[1],
        api.ORCH.Act("resume", "own-lane", "stalled resume"),
        owner="controller",
        now=0,
        repo=str(repo),
    )

    def projection_contract(_cfg, rows, **kwargs):
        return {
            "schema": "dispatch_action@1",
            "state": "work",
            "actions": [{**monitored, "lane": "own-lane", "item": "own-lane"}],
            "peers": [],
            "caps": {},
            "fingerprint": api.ACT.fingerprint(rows, [], "work", {}),
            "tick_id": "tick:deadline",
            "unchanged": False,
            "actions_total": len(rows),
            "actions_omitted": 0,
        }

    monkeypatch.setattr(api.ACT, "contract", projection_contract)
    first = api.dispatch(repo, agent="controller", mode="tick", briefs=False, now=0)
    assert first.exit == 0 and first.data["unchanged"] is False
    assert first.data["actions"]
    fp = first.data["fingerprint"]
    deadline = first.data["actions"][0]["deadline_at"]

    before = api.dispatch(
        repo,
        agent="controller",
        mode="tick",
        briefs=False,
        now=deadline - 1,
        since=fp,
    )
    assert before.data["unchanged"] is True
    assert not before.data["actions"]

    after = api.dispatch(
        repo, agent="controller", mode="tick", briefs=False, now=deadline, since=fp
    )
    assert after.data["unchanged"] is False
    assert after.data["fingerprint"] != fp
    assert any(action["verb"] == "resume" for action in after.data["actions"])
    newer = after.data["fingerprint"]

    same_epoch = api.dispatch(
        repo,
        agent="controller",
        mode="tick",
        briefs=False,
        now=deadline + 1,
        since=newer,
    )
    assert same_epoch.data["unchanged"] is True
    assert not same_epoch.data["actions"]
    log = EventLog(repo, "controller")
    audits = [event for event in log.read_all() if event.kind == "dispatch.acted"]
    for fingerprint in (fp, newer):
        assert (
            sum(
                event.kind == "dispatch.acted" and event.data.get("fingerprint") == fingerprint
                for event in audits
            )
            == 1
        )


def test_completed_tick_retains_pending_when_pause_not_proven(repo, monkeypatch):
    from ddflow.api import dispatch as api

    fp = "b" * 24
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    stream = {"fingerprint": fp, "tick_id": f"tick:{fp}", "state": "work", "actions": []}
    assert api._begin_tick(log, stream) == "reserve"
    pending, done = api._tick_paths(repo, fp)
    with log.transaction():
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": fp,
                "tick_id": stream["tick_id"],
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    checkpoint = api._verified_pause_checkpoint(log, lambda: api._rebuild_index(log))
    original_verify = api._verified_pause_checkpoint
    original_write = api._write_pause

    monkeypatch.setattr(api, "_verified_pause_checkpoint", lambda *_, **__: {"paused": True})
    monkeypatch.setattr(api, "_write_pause", lambda *args, **kwargs: False)
    result = api._complete_marker_locked(log, stream, done, pending, checkpoint)

    assert result is False
    assert pending.exists() and done.exists()
    monkeypatch.setattr(api, "_write_pause", original_write)
    restored = original_verify(log, lambda: None)
    monkeypatch.setattr(api, "_verified_pause_checkpoint", original_verify)
    assert api._complete_marker_locked(log, stream, done, pending, restored) is True
    assert not pending.exists()
    audits = [
        event
        for event in log.read_all()
        if event.kind == "dispatch.acted" and event.data.get("fingerprint") == fp
    ]
    assert len(audits) == 1


def test_pause_checkpoint_failure_is_unavailable_with_bounded_retry(repo, monkeypatch):
    from conftest import run_cli

    from ddflow.api import dispatch as api

    run_cli(repo, "init")
    EventLog(repo, "controller").append(
        "dispatch.paused", "dispatch", {"paused": False, "controller": "controller"}
    )
    assert api.dispatch(repo, agent="controller", pause=False, briefs=False).exit == 0

    def failed_publication(*_args, **_kwargs):
        raise OSError("simulated derived-checkpoint I/O failure")

    monkeypatch.setattr(api, "_write_pause", failed_publication)
    first = api.dispatch(repo, agent="controller", pause=True, briefs=False)
    # The durable transition is committed; only its derived checkpoint failed.
    flags = [
        event
        for event in EventLog(repo, "controller").read_all()
        if event.kind == "dispatch.paused"
    ]
    assert [event.data["paused"] for event in flags] == [False, True]
    assert first.exit == 2
    assert first.data["state"] == "blocked"
    assert first.data["next_check_s"] > 0

    # Reproduce the same checkpoint block at the existing component seam: a matching cursor
    # may discard redundant work, but it must never turn unavailable proof into healthy output.
    monkeypatch.setattr(
        api, "_set_pause", lambda *_args, **_kwargs: "simulated derived-checkpoint I/O failure"
    )
    retry = api.dispatch(
        repo,
        agent="controller",
        briefs=False,
        pause=True,
        since=first.data["fingerprint"],
    )
    assert retry.exit == 2
    assert retry.data["state"] == "blocked"
    assert retry.data["next_check_s"] > 0
    assert retry.data["unchanged"] is True
    assert retry.data["actions"] == []


@pytest.mark.parametrize(
    "transition", ["item.abandoned", "item.completed", "item.reopened", "item.reworked"]
)
@pytest.mark.parametrize("order", ["before-claim", "during-claim"])
def test_launch_allowance_tracks_one_charge_per_work_generation(cfg, transition, order):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    cfg.dispatch.launches_per_h = 2

    def event(kind, at):
        data = (
            {"holder": "worker", "at": float(at), "ttl_s": 1800} if kind == "lease.acquired" else {}
        )
        return Event(
            kind=kind,
            subject="WORK",
            agent="worker",
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
            data=data,
        )

    events = [event("lease.acquired", 1), event("item.started", 2)]
    if order == "before-claim":
        events.append(event(transition, 3))
    events.append(event("lease.acquired", 4))
    if order == "during-claim":
        events.extend([event(transition, 5), event("lease.acquired", 6)])

    assert remaining_launches(events, cfg, now=10) == 0


def test_deeply_nested_audit_record_returns_bounded_unavailable(repo, monkeypatch):
    from conftest import run_cli

    from ddflow.api import dispatch as api
    from ddflow.core.events import Event

    original_from_json = Event.from_json
    reads = 0

    def decode_deep_record(line):
        nonlocal reads
        if line.startswith('{"a":'):
            reads += 1
            raise RecursionError("deeply nested audit record")
        return original_from_json(line)

    # Exercise the decoder's exception at its real seam; newer JSON decoders may
    # accept a deeply nested record which older supported versions reject.
    monkeypatch.setattr(Event, "from_json", staticmethod(decode_deep_record))
    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    with log.shard.open("a", encoding="utf-8") as shard:
        shard.write('{"a":' + "[" * 10000 + "]" * 10000 + "}\n")

    result = api.dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 2
    assert result.data["state"] == "blocked"
    assert result.data["next_check_s"] > 0

    with pytest.raises(ValueError):
        api._audit_locations(log)
    before_appended = reads
    size = log.shard.stat().st_size
    assert pause_api._appended_events(log.shard, 0, size, limit=size) is None
    assert reads > before_appended


def test_zero_budget_owned_nudge_stays_suppressed():
    owned = [{"verb": "NUDGE", "lane": "worker-a", "mode": "auto"}]
    assert projection._allowed_resume_moves(owned, [], {"wait": "auto"}, set()) == []
    assert projection._render([], []) == "nothing to start now"

    adoptable = [{"verb": "NUDGE", "lane": "worker-b", "mode": "auto"}]
    assert (
        projection._allowed_resume_moves(adoptable, [], {"wait": "auto"}, {"worker-b"}) == adoptable
    )
