"""The durable chain follows actual item completion through the lane ledger."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from conftest import run_cli

from ddflow.api import batch
from ddflow.api.knowledge import bug_invalid
from ddflow.api.lane_assignment import lane_assign
from ddflow.api.rename import rename
from ddflow.config import Config
from ddflow.core.events import Event
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import _HELD, _held_key
from ddflow.infra.procowner import Instance
from ddflow.services.lanes import owner as OW
from ddflow.services.lanes.chain_records import ChainLedger
from ddflow.surfaces.mcp import Server


def _run(repo, *args, agent="controller"):
    code, out, err = run_cli(repo, *args, agent=agent)
    assert code == 0, out + err
    return out


def _person_sets(repo, section: str, line: str) -> None:
    """A setting as a person writes it, in the machine-local file: an agent's `ddflow config`
    may not."""
    local = repo / ".ddflow" / "local" / "config.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    with local.open("a") as config:
        config.write(f"\n[{section}]\n{line}\n")


def _assigned_lane(repo):
    data = json.loads(_run(repo, "--json", "lanes", "--all"))
    return next(lane for lane in data["lanes"] if lane["name"] == "delivery")


def test_completing_chain_items_records_and_projects_progress(repo):
    _run(repo, "init")
    # This test exercises the normal completion write, independent of the gate policy.
    with (repo / ".ddflow" / "config.toml").open("a") as config:
        config.write("\n[gates]\nrequire_outcome = false\nrequired = []\n")
        config.write("\n[agent]\nreviewer_family_must_differ = false\n")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(
        repo,
        "task",
        "add",
        "Second",
        "--title",
        "Second test task",
        "--globs",
        "second.py",
        "--needs",
        "First",
    )
    _run(
        repo, "lanes", "assign", "delivery", "--items", "First,Second", "--handle", "native-handle"
    )
    assigned = _assigned_lane(repo)
    assert (assigned["controller"], assigned["handle"]) == ("controller", "native-handle")
    assert (assigned["chain"], assigned["cursor"], assigned["next_item"]) == (
        ["First", "Second"],
        0,
        "First",
    )

    _run(repo, "claim", "First", "--no-worktree", agent="delivery")
    _run(repo, "complete", "First", agent="delivery")

    advanced = _assigned_lane(repo)
    assert (advanced["cursor"], advanced["next_item"]) == (1, "Second")

    _run(repo, "claim", "Second", "--no-worktree", agent="delivery")
    _run(repo, "complete", "Second", agent="delivery")

    ended = _assigned_lane(repo)
    assert (ended["cursor"], ended["next_item"]) == (2, "")
    events = [
        event.kind
        for event in EventLog(repo).read_all()
        if event.subject == "delivery"
        and event.kind in ("lane.assigned", "lane.chain.advanced", "lane.chain.ended")
    ]
    assert events == ["lane.assigned", "lane.chain.advanced", "lane.chain.ended"]


def test_session_assignment_is_shared_and_refuses_a_peer(repo):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")

    reply = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_session",
                "arguments": {"action": "assign", "lane": "delivery", "text": "First"},
            },
        }
    )["result"]
    assert not reply.get("isError"), reply
    assigned = json.loads(reply["content"][0]["text"])
    assert (assigned["lane"], assigned["chain"], assigned["next_item"]) == (
        "delivery",
        ["First"],
        "First",
    )

    _run(repo, "session", "assign", "delivery", "--items", "First")
    code, out, err = run_cli(
        repo, "session", "assign", "delivery", "--items", "First", agent="peer"
    )
    assert code == 3 and "already has an unfinished chain" in out + err

    records = [event for event in EventLog(repo).read_all() if event.kind == "lane.assigned"]
    assert len(records) == 1
    assert records[0].data["controller"] == "controller"


def test_assignment_recognizes_the_process_of_a_legacy_owner(repo, monkeypatch):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    log = EventLog(repo, "controller")
    legacy = Instance("", "boot", "namespace", "host", 123, "start")
    assert OW.record_claim(log, Config.load(repo), "delivery", legacy) is not None

    peer = replace(legacy, session="peer", pid=124)
    monkeypatch.setattr(OW, "current_instance", lambda _cfg: peer)
    refused = lane_assign(repo, "delivery", "First", agent="controller")
    assert refused.exit == 3 and "belongs to another controller" in refused.reason
    assert not any(e.kind == "lane.assigned" for e in log.read_all())

    discovered = replace(legacy, session="discovered")
    monkeypatch.setattr(OW, "current_instance", lambda _cfg: discovered)
    assigned = lane_assign(repo, "delivery", "First", agent="controller")
    assert assigned.ok, assigned.reason
    (record,) = [e for e in log.read_all() if e.kind == "lane.assigned"]
    assert record.data["controller"] == "discovered"


def test_opaque_handle_is_redacted_before_append_and_can_be_hidden_by_the_knob(repo):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _person_sets(repo, "session", 'redact_extra = ["fixture-handle-mask"]')

    _run(repo, "lanes", "assign", "delivery", "--items", "First", "--handle", "fixture-handle-mask")

    record = next(event for event in EventLog(repo).read_all() if event.kind == "lane.assigned")
    assert record.data["handle"] != "fixture-handle-mask"
    assert "REDACTED" in _assigned_lane(repo)["handle"]

    _run(repo, "lanes", "assign", "delivery", "--items", "First", "--handle", "fixture-handle-mask")
    assert sum(event.kind == "lane.assigned" for event in EventLog(repo).read_all()) == 1

    _person_sets(repo, "lanes", "chain_ledger = false")
    code, text, _ = run_cli(repo, "--json", "lanes", "--all", agent="controller")
    assert code in (0, 2), text
    assert all("chain" not in row for row in json.loads(text)["lanes"])
    code, out, err = run_cli(
        repo, "lanes", "assign", "delivery", "--items", "First", agent="controller"
    )
    assert code == 3 and "chain_ledger is off" in out + err


@pytest.mark.parametrize(
    ("verb", "cause"), [("remove", "task.removed"), ("abandon", "item.abandoned")]
)
def test_terminal_chain_head_ends_assignment_without_completing_it(repo, verb, cause):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(repo, "task", "add", "Second", "--title", "Second test task", "--globs", "second.py")
    _run(repo, "task", "add", "Third", "--title", "Third test task", "--globs", "third.py")
    _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")

    _run(repo, verb, "First", "--reason", "work is no longer planned")

    ended = _assigned_lane(repo)
    assert (ended["cursor"], ended["next_item"]) == (0, "")
    records = [
        event
        for event in EventLog(repo).read_all()
        if event.kind == "lane.chain.ended" and event.subject == "delivery"
    ]
    assert len(records) == 1 and records[0].data["cause"] == cause
    _run(repo, "lanes", "assign", "replacement", "--items", "Second")
    _run(repo, "lanes", "assign", "delivery", "--items", "Third")
    assert _assigned_lane(repo)["next_item"] == "Third"


@pytest.mark.parametrize("removed", ["First", "Second"])
def test_readded_task_can_run_in_a_lane_chain(repo, removed):
    _run(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as config:
        config.write("\n[gates]\nrequire_outcome = false\nrequired = []\n")
        config.write("\n[agent]\nreviewer_family_must_differ = false\n")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(repo, "task", "add", "Second", "--title", "Second test task", "--globs", "second.py")
    _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")
    _run(repo, "remove", removed, "--reason", "old definition withdrawn")
    _run(repo, "task", "add", removed, "--title", "Replacement task", "--readd")
    if removed == "First":
        assert _assigned_lane(repo)["next_item"] == ""
        _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")

    first = _assigned_lane(repo)
    assert (first["cursor"], first["next_item"]) == (0, "First")
    _run(repo, "claim", "First", "--no-worktree", agent="delivery")
    _run(repo, "complete", "First", agent="delivery")
    second = _assigned_lane(repo)
    assert (second["cursor"], second["next_item"]) == (1, "Second")
    advance = [e for e in EventLog(repo).read_all() if e.kind == "lane.chain.advanced"]
    assert len(advance) == 1 and advance[0].data["item"] == "First"


@pytest.mark.parametrize(
    ("kind", "cursor", "cause"),
    [("item.completed", 2, ""), ("item.abandoned", 1, "item.abandoned")],
)
def test_readding_a_terminal_task_preserves_its_state_in_a_pending_chain(kind, cursor, cause):
    events = [
        Event(kind="task.added", subject="First"),
        Event(kind="task.added", subject="Second"),
        Event(
            id="assignment",
            kind="lane.assigned",
            subject="delivery",
            data={"controller": "controller", "chain": ["First", "Second"]},
        ),
        Event(kind=kind, subject="Second"),
        Event(kind="task.removed", subject="Second"),
        Event(kind="task.added", subject="Second"),
        Event(kind="item.completed", subject="First"),
    ]
    chain = ChainLedger.from_events(events).by_lane["delivery"]
    assert (chain.cursor, chain.cause, chain.next_item) == (cursor, cause, "")


@pytest.mark.parametrize("transition", ["reopen", "restart", "abandon"])
def test_chain_follows_queue_transitions_after_finish(repo, transition):
    _run(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as config:
        config.write("\n[gates]\nrequire_outcome = false\nrequired = []\n")
        config.write("\n[agent]\nreviewer_family_must_differ = false\n")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(repo, "task", "add", "Second", "--title", "Second test task", "--globs", "second.py")
    _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")

    if transition == "restart":
        _run(repo, "abandon", "First", "--reason", "retire first attempt")
        _run(repo, "claim", "First", "--no-worktree", agent="delivery")
        assert _assigned_lane(repo)["next_item"] == ""
        _run(repo, "lanes", "assign", "delivery", "--items", "First,Second", agent="delivery")
    else:
        _run(repo, "claim", "First", "--no-worktree", agent="delivery")
        _run(repo, "complete", "First", agent="delivery")
        assert _assigned_lane(repo)["next_item"] == "Second"
        if transition == "reopen":
            _run(repo, "block", "First", "--reopen", "--reason", "repeat first task")
        else:
            _run(repo, "abandon", "First", "--force", "--reason", "withdraw first task")

    lane = _assigned_lane(repo)
    assert (lane["cursor"], lane["next_item"]) == (0, "" if transition == "abandon" else "First")
    events = EventLog(repo).read_all()
    ends = [e for e in events if e.kind == "lane.chain.ended"]
    if transition == "reopen":
        assert not ends
        _run(repo, "unblock", "First")
        _run(repo, "claim", "First", "--no-worktree", agent="delivery")
        _run(repo, "complete", "First", agent="delivery")
        assert _assigned_lane(repo)["next_item"] == "Second"
    else:
        (end,) = ends
        (abandoned,) = [e for e in events if e.kind == "item.abandoned"]
        assert (end.data["cause"], end.data["item"], end.lamport) == (
            "item.abandoned",
            "First",
            abandoned.lamport + 1,
        )


def test_assignment_accepts_historical_event_kinds(repo):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    old = Event(
        kind="commit.authored",
        subject="old-commit",
        data={},
        agent="legacy",
        lamport=1,
        ts="2020-01-01T00:00:00Z",
    )
    old = replace(old, id=old.compute_id())
    (repo / ".ddflow/events/legacy.jsonl").write_text(old.to_json() + chr(10), encoding="utf-8")

    _run(repo, "lanes", "assign", "delivery", "--items", "First")
    assert _assigned_lane(repo)["next_item"] == "First"


@pytest.mark.parametrize("kind", ["item.reopened", "item.reworked"])
def test_reopened_predecessor_rewinds_only_the_active_chain(kind):
    assigned = Event(
        id="assignment",
        kind="lane.assigned",
        subject="delivery",
        data={"controller": "controller", "chain": ["First", "Second"]},
    )
    first = Event(kind="item.completed", subject="First")
    second = Event(kind="item.completed", subject="Second")
    reopened = Event(kind=kind, subject="First")
    stale_end = Event(
        kind="lane.chain.ended",
        subject="delivery",
        data={"assignment": "assignment", "cursor": 2, "item": "Second"},
    )

    active = ChainLedger.from_events([assigned, first, reopened, second, stale_end]).by_lane[
        "delivery"
    ]
    assert (active.cursor, active.next_item) == (0, "First")

    ended = ChainLedger.from_events([assigned, first, second, reopened]).by_lane["delivery"]
    assert (ended.cursor, ended.next_item) == (2, "")


@pytest.mark.parametrize("verb", ["batch", "rename"])
def test_terminal_writers_record_the_same_chain_end(repo, verb):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(repo, "task", "add", "Second", "--title", "Second test task", "--globs", "second.py")
    _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")

    if verb == "batch":
        result = batch.apply(repo, [], abandon={"First": "withdraw work"}, agent="controller")
        assert result.ok, result.reason
    else:
        _run(repo, "rename", "First", "Moved")

    events = EventLog(repo).read_all()
    terminal = next(e for e in events if e.kind == "item.abandoned" and e.subject == "First")
    ended = [e for e in events if e.kind == "lane.chain.ended" and e.subject == "delivery"]
    assert len(ended) == 1
    assert ended[0].lamport == terminal.lamport + 1
    assert ended[0].data["cause"] == "item.abandoned"


@pytest.mark.parametrize("route", ["batch", "rename", "bug_invalid"])
def test_nested_terminal_routes_replay_before_taking_append_lock(repo, monkeypatch, route):
    _run(repo, "init")
    log = EventLog(repo, "controller")
    if route == "bug_invalid":
        _run(repo, "bug", "found", "--id", "B1", "--summary", "Fixture finding")
        subject = next(e.data["fix_task"] for e in log.read_all() if e.kind == "bug.found")
    else:
        _run(repo, "task", "add", "First", "--title", "Fixture task", "--globs", "first.py")
        subject = "First"
    _run(repo, "lanes", "assign", "delivery", "--items", subject)
    before = ChainLedger.from_events
    depths = []

    def measure(events):
        depths.append(_HELD.get(_held_key(log.lock_path), 0))
        return before(events)

    monkeypatch.setattr(ChainLedger, "from_events", measure)
    if route == "batch":
        result = batch.apply(repo, [], abandon={subject: "withdraw"}, agent="controller")
    elif route == "rename":
        result = rename(repo, subject, "Moved", agent="controller")
    else:
        result = bug_invalid(repo, "B1", reason="fixture finding disproved", agent="controller")

    assert result.ok, result.reason
    assert depths == [0]
    assert any(e.kind == "lane.chain.ended" and e.subject == "delivery" for e in log.read_all())


@pytest.mark.parametrize("with_followup", [False, True], ids=["plain", "skip-followup"])
def test_stale_backlog_recovery_prepares_chain_replay_before_append_lock(
    repo, monkeypatch, with_followup
):
    from test_recovery_safe_pass import _stale_backlog_plan

    from ddflow.services import recovery

    log, _tree, action = _stale_backlog_plan(repo)
    log.append("lane.assigned", "delivery", {"controller": "seed", "chain": ["T1"]})
    if with_followup:
        log.append(
            "task.added",
            "Followup",
            {"title": "Re-run CI", "followup_of": "T1", "followup_gate": "ci"},
        )
        log.append("lane.assigned", "checks", {"controller": "seed", "chain": ["Followup"]})
    original = ChainLedger.from_events
    depths = []

    def measure(events):
        depths.append(_HELD.get(_held_key(log.lock_path), 0))
        return original(events)

    monkeypatch.setattr(ChainLedger, "from_events", measure)
    [settlement] = recovery.apply(repo, log, "recovery-test", [action])

    assert settlement["applied"], settlement
    kinds = {"item.abandoned", "task.removed", "lane.chain.ended"}
    audit = [e for e in log.read_all() if e.kind in kinds]
    expected = [
        ("item.abandoned", "T1"),
        ("lane.chain.ended", "delivery"),
    ]
    if with_followup:
        expected += [("task.removed", "Followup"), ("lane.chain.ended", "checks")]
    assert [(e.kind, e.subject) for e in audit] == expected
    for index in range(1, len(audit), 2):
        assert audit[index].lamport == audit[index - 1].lamport + 1
    assert depths == [0]


def test_batch_audit_respects_an_earlier_alongside_reopen(repo):
    _run(repo, "init")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(repo, "task", "add", "Second", "--title", "Second test task", "--globs", "second.py")
    _run(repo, "lanes", "assign", "delivery", "--items", "First,Second")
    log = EventLog(repo, "controller")
    log.append("item.completed", "First", {"kind": "task"})

    result = batch.apply(
        repo,
        [],
        abandon={"Second": "withdraw"},
        agent="controller",
        alongside=lambda _st, _result: [("item.reopened", "First", {"reason": "rework"})],
        alongside_first=True,
    )

    assert result.ok, result.reason
    assert _assigned_lane(repo)["next_item"] == "First"
    events = log.read_all()
    reopened = next(e for e in events if e.kind == "item.reopened" and e.subject == "First")
    abandoned = next(e for e in events if e.kind == "item.abandoned" and e.subject == "Second")
    assert reopened.lamport < abandoned.lamport
    assert not any(e.kind == "lane.chain.ended" for e in events)
