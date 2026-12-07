from pathlib import Path

import pytest

from ddflow.api.changes import report
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import hookdoors, lane_directive
from ddflow.services.lanes import registry


@pytest.mark.parametrize("route", ["native", "supervised"])
def test_lane_milestones_reach_only_the_controller_once(tmp_path: Path, route: str):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.min_interval_s = 0
    lead = EventLog(tmp_path, "lead")
    peer = EventLog(tmp_path, "peer")
    worker = EventLog(tmp_path, "worker")
    assert hookdoors.start_cursor(tmp_path, lead, "lead")
    assert hookdoors.start_cursor(tmp_path, peer, "peer")
    if route == "native":
        worker.append("item.started", "ONE", {})  # native claim can win the launch-note race
        lane_directive.record(
            lead,
            cfg,
            "lead-session",
            "worker",
            "private brief",
            item="ONE",
            agent_id="native-handle",
        )
        lane_directive.record(
            peer,
            cfg,
            "peer-session",
            "worker",
            "unrelated directive",
            item="ONE",
            agent_id="other-handle",
        )
    else:
        registry.write(
            registry.Entry(
                lane="worker", repo=str(tmp_path), master="lead", holder="worker", item="ONE"
            )
        )

    worker.append("item.started", "ONE", {})
    worker.append("item.started", "ONE", {})
    worker.append("item.started", "TWO", {})
    worker.append("ask.requested", "approval-1", {"id": "approval-1", "text": "private question"})
    worker.append("ask.requested", "bot-ask", {"id": "bot-ask", "bot_answerable": True})
    worker.append("item.blocked", "TWO", {"reason": "private blocker details"})
    worker.append("worktree.merged", "ONE", {"sha": "12345678901234567"})
    worker.append("item.completed", "ONE", {})
    assert hookdoors.mcp_note(tmp_path, peer, cfg, "peer") == ""

    reports = "\n".join(hookdoors.mcp_note(tmp_path, lead, cfg, "lead") for _ in range(10))
    for verb in ("started", "handed off", "awaits approval", "blocked", "merged", "completed"):
        assert reports.count(f"{verb} by worker") == 1
    assert "private" not in reports
    assert "bot-ask" not in reports
    worker.append("item.started", "TWO", {})
    assert "handed off by worker" in hookdoors.mcp_note(tmp_path, lead, cfg, "lead")
    worker.append("item.started", "TWO", {})  # retry across cursor advances
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""

    if route == "native":
        worker.append("session.ended", "worker-session", {"summary": "private transcript"})
    else:
        worker.append("lane.ended", "TWO", {"lane": "worker", "item": "TWO", "class": "ok"})
    terminal = hookdoors.mcp_note(tmp_path, lead, cfg, "lead")
    assert ("ended by worker" if route == "native" else "finished by worker") in terminal
    assert "completed" not in terminal and "private" not in terminal
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""
    assert hookdoors.mcp_note(tmp_path, peer, cfg, "peer") == ""
    assert not report(tmp_path, {"all": True, "kind": "lane"}, agent="peer").data["entries"]


def test_changes_delivers_lane_reports_that_did_not_fit_an_mcp_note(tmp_path: Path):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.min_interval_s = 0
    cfg.changes.brief_max_lines = 1
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    lane_directive.record(
        lead, cfg, "lead-session", "worker", "brief", item="ONE", agent_id="native-handle"
    )
    worker.append("item.started", "ONE", {})
    worker.append("item.started", "TWO", {})
    assert "started by worker" in hookdoors.mcp_note(tmp_path, lead, cfg, "lead")
    entries = report(tmp_path, {}, agent="lead").data["entries"]
    assert [entry["verb"] for entry in entries] == ["handed off"]
    assert not report(tmp_path, {}, agent="lead").data["entries"]


@pytest.mark.parametrize("claimed", [True, False])
def test_fast_native_approval_and_exit_survive_a_late_directive(tmp_path: Path, claimed: bool):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.min_interval_s = 0
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    if claimed:
        worker.append("item.started", "ONE", {})
    worker.append("ask.requested", "a1", {"id": "a1", "subject": "ONE"})
    worker.append("session.ended", "worker-session", {"summary": "private result"})
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""
    lane_directive.record(lead, cfg, "controller", "worker", "brief", item="ONE", agent_id="handle")
    delivered = [row["verb"] for row in report(tmp_path, {}, agent="lead").data["entries"]]
    assert delivered == ["started", "awaits approval", "ended"]
    assert not report(tmp_path, {}, agent="lead").data["entries"]


def test_a_temporarily_unreadable_supervised_owner_does_not_ack_the_reports(tmp_path: Path):
    from ddflow.services.spawn import notify

    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.min_interval_s = 0
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    entry = registry.Entry(
        lane="worker", repo=str(tmp_path), master="lead", holder="worker", item="ONE"
    )
    registry.write(entry)
    registry.path(tmp_path, "worker").write_text("{partial", encoding="utf-8")
    worker.append("item.started", "ONE", {})
    with pytest.raises(notify.MasterUnavailable):
        hookdoors.push(tmp_path, lead, cfg, "lead")
    assert report(tmp_path, {}, agent="lead").exit == 2
    registry.write(entry)
    assert "started by worker" in hookdoors.mcp_note(tmp_path, lead, cfg, "lead")
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""


def test_new_blocker_after_resuming_the_same_item_is_reported(tmp_path: Path):
    (tmp_path / ".ddflow").mkdir()
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    registry.write(
        registry.Entry(
            lane="worker", repo=str(tmp_path), master="lead", holder="worker", item="ONE"
        )
    )
    worker.append("item.started", "ONE", {})
    worker.append("item.blocked", "ONE", {"reason": "first"})
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == [
        "started",
        "blocked",
    ]
    worker.append("item.started", "ONE", {})
    worker.append("item.started", "ONE", {})
    worker.append("item.blocked", "ONE", {"reason": "second"})
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == [
        "handed off",
        "blocked",
    ]


def test_a_supervised_start_precedes_a_terminal_exit_in_one_note(tmp_path: Path):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    worker.append("item.started", "ONE", {})
    registry.write(
        registry.Entry(
            lane="worker",
            repo=str(tmp_path),
            master="lead",
            holder="worker",
            item="ONE",
            started_at=9_999_999_999.0,
        )
    )
    worker.append(
        "lane.ended",
        "ONE",
        {"lane": "worker", "item": "ONE", "class": "ok", "detail": "private transcript"},
    )
    note = hookdoors.mcp_note(tmp_path, lead, cfg, "lead")
    assert 0 <= note.index("started by worker") < note.index("finished by worker")
    assert "private" not in note


@pytest.mark.parametrize("unmatched_ask", [False, True])
def test_native_exit_without_a_claim_survives_a_late_directive(tmp_path: Path, unmatched_ask: bool):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    if unmatched_ask:
        worker.append("ask.requested", "different-ask", {"id": "different-ask", "subject": "OTHER"})
    worker.append("session.ended", "worker-session", {})
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""
    lane_directive.record(lead, cfg, "controller", "worker", "brief", item="ONE", agent_id="handle")
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == [
        "started",
        "ended",
    ]
    worker.append("item.started", "ONE", {})
    assert not report(tmp_path, {}, agent="lead").data["entries"]


def test_a_supervised_terminal_resets_the_next_run_on_the_same_lane(tmp_path: Path):
    (tmp_path / ".ddflow").mkdir()
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    hookdoors.start_cursor(tmp_path, lead, "lead")
    entry = registry.Entry(
        lane="worker", repo=str(tmp_path), master="lead", holder="worker", item="ONE"
    )
    registry.write(entry)
    worker.append("item.started", "ONE", {})
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == ["started"]
    worker.append("lane.ended", "ONE", {"lane": "worker", "item": "ONE", "class": "ok"})
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == ["finished"]
    registry.write(entry)
    worker.append("item.started", "ONE", {})
    assert [r["verb"] for r in report(tmp_path, {}, agent="lead").data["entries"]] == ["started"]


def test_manual_changes_replays_owned_lane_when_push_is_disabled(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.enabled = False
    lead = EventLog(tmp_path, "lead")
    worker = EventLog(tmp_path, "worker")
    assert not report(tmp_path, {}, agent="lead").data["entries"]
    lane_directive.record(lead, cfg, "controller", "worker", "brief", item="ONE", agent_id="handle")
    worker.append("item.started", "ONE", {})
    worker.append("worktree.merged", "ONE", {"sha": "0123456789abcdef"})
    worker.append("item.completed", "ONE", {})
    worker.append("session.ended", "worker-session", {})
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""
    assert [e["verb"] for e in report(tmp_path, {}, agent="lead").data["entries"]] == [
        "started",
        "merged",
        "completed",
        "ended",
    ]
    assert not report(tmp_path, {}, agent="lead").data["entries"]


@pytest.mark.parametrize("existing_cursor", [False, True])
def test_supervised_route_exists_before_claim_can_publish_a_start(
    tmp_path: Path, monkeypatch, existing_cursor: bool
):
    from types import SimpleNamespace

    from ddflow.api import spawn_run
    from ddflow.core import outcome as O

    (tmp_path / ".ddflow").mkdir()
    cfg = Config.load(tmp_path)
    cfg.changes.min_interval_s = 0
    lead = EventLog(tmp_path, "lead")
    if existing_cursor:
        hookdoors.start_cursor(tmp_path, lead, "lead")
    notes = []

    def claim(repo, item, *, agent, note):
        EventLog(repo, agent).append("item.started", item, {})
        notes.append(hookdoors.mcp_note(repo, lead, cfg, "lead"))
        return O.ok("claim", holder=agent, worktree="worker-tree")

    monkeypatch.setattr(spawn_run, "claim", claim)
    monkeypatch.setattr(spawn_run, "launch_brief", lambda *a: "")
    monkeypatch.setattr(spawn_run, "job_detach", lambda *a, **kw: O.ok("job", pid=1))
    template = SimpleNamespace(
        name="test", route="local", harness="", budget_usd=0.0, digest=lambda: "test"
    )
    result = spawn_run._start(tmp_path, template, "ONE", "lead", 0)

    assert result.ok
    assert f"started by {result.data['lane']['holder']}" in notes[0]
    assert hookdoors.mcp_note(tmp_path, lead, cfg, "lead") == ""
