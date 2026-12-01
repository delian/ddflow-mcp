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
    worker.append("item.started", "ONE", {})  # retry across cursor advances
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
