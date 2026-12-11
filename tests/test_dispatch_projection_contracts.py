"""Regression coverage for tick/projection boundaries from independent review.

These probes exercise complete call paths or deterministic contract interleavings; no
fixture assumes that a truncated diff or a partially rendered helper is the full file.
"""

from __future__ import annotations

import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace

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
