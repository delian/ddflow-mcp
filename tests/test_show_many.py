"""`ddflow show ID...` and `--compact`: several ids from ONE load of the queue (AE-show-many-compact)."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.api.reporting import records
from ddflow.infra.log import EventLog


def _queue(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "first", "--globs", "a.py")
    run_cli(repo, "task", "add", "T2", "--title", "second", "--globs", "b.py", "--needs", "T1")
    run_cli(repo, "task", "add", "T3", "--title", "third", "--globs", "c.py")


def test_compact_rows_for_three_ids_and_an_unknown_one(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "show", "--compact", "T1", "T2", "T3", "NOPE")
    assert code == 0, err
    rows = out.strip().splitlines()
    assert len(rows) == 4, out
    assert rows[0].startswith("T1 [task] open") and "holder=-" in rows[0], rows[0]
    assert "needs=T1" in rows[1], rows[1]
    assert rows[3] == "NOPE UNKNOWN", rows[3]


def test_json_many_reports_missing_and_one_id_stays_unchanged(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "--json", "show", "--compact", "T1", "T2", "NOPE")
    assert code == 0, err
    body = json.loads(out)
    assert body["missing"] == ["NOPE"] and body["count"] == 3
    assert body["items"][1]["needs"] == ["T1"] and body["items"][0]["step"]
    # a single id without --compact is the old whole-item show
    assert json.loads(run_cli(repo, "--json", "show", "T1")[1])["id"] == "T1"


def test_three_ids_cost_one_queue_load(repo, monkeypatch):
    _queue(repo)
    real, calls = records._load, []

    def counting(*a, **k):
        calls.append(a)
        return real(*a, **k)

    monkeypatch.setattr(records, "_load", counting)
    out = records.show_many(repo, ["T1", "T2", "T3"], compact=True)
    assert out.exit == 0 and out.data["item"]["count"] == 3
    assert len(calls) == 1, calls


def test_many_rows_keep_gates_and_text_costs_one_load(repo, monkeypatch):
    _queue(repo)
    out = records.show_many(repo, ["T1", "T2"])
    assert out.data["item"]["items"][0]["gates"]["pipeline"]
    real, calls = records._load, []
    monkeypatch.setattr(records, "_load", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    from types import SimpleNamespace

    from ddflow.surfaces.commands import reporting as CR

    ctx = SimpleNamespace(repo=repo, json=False, requested_agent="", cfg=None)
    a = SimpleNamespace(id="T1", ids=["T2", "T3"], compact=False, history=False)
    assert CR.cmd_show(a, ctx) == 0
    assert len(calls) == 1, calls


def test_a_record_that_cannot_be_read_is_an_error_not_unknown(repo, monkeypatch):
    from ddflow.core import outcome as O

    _queue(repo)
    real = records.show

    def flaky(repo_, rid, **k):
        if rid == "BAD":
            return O.failed("show", "rule 'BAD' could not be read: malformed", id=rid, item=None)
        return real(repo_, rid, **k)

    monkeypatch.setattr(records, "show", flaky)
    body = records.show_many(repo, ["T1", "BAD", "NOPE"]).data["item"]
    assert body["errors"] == ["BAD"] and body["missing"] == ["NOPE"]
    assert "malformed" in body["items"][1]["error"]


def test_mcp_show_takes_ids_and_compact(repo):
    from helpers import tool_json

    from ddflow.surfaces.mcp import Server

    _queue(repo)
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_show",
                "arguments": {"id": "T1", "ids": ["T2", "NOPE"], "compact": True},
            },
        }
    )
    body = tool_json(reply["result"])
    assert [r["id"] for r in body["items"]] == ["T1", "T2", "NOPE"]
    assert body["missing"] == ["NOPE"] and body["items"][1]["needs"] == ["T1"]


@pytest.mark.parametrize("beside", [{"ids": ["T2"]}, {"ids": ["NOPE"]}, {"compact": True}])
def test_a_report_refuses_what_it_would_drop(repo, beside):
    """Bug B887562b723: over MCP the report of the first id came back, and nothing said that the
    others were ignored."""
    from ddflow.surfaces.mcp import Server

    _queue(repo)

    def show(**arguments):
        call = {"name": "ddflow_show", "arguments": {"id": "T1", "report": True, **arguments}}
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        return Server(repo).handle(msg)["result"]

    got = show(**beside)
    text = got["content"][0]["text"]
    assert got["_meta"]["exit"] == 3, text[:300]
    assert f"`{next(iter(beside))}`" in text and "one call per id" in text, text[:300]
    assert show()["_meta"]["exit"] == 0 and show(ids=[], compact=False)["_meta"]["exit"] == 0


def test_cli_renders_an_unreadable_record_as_such_and_exits_nonzero(repo, monkeypatch):
    from types import SimpleNamespace

    from ddflow.core import outcome as O
    from ddflow.surfaces.commands import reporting as CR

    _queue(repo)
    real = records.show
    monkeypatch.setattr(
        records, "show",
        lambda r, rid, **k: O.failed("show", "rule 'BAD' malformed", id=rid, item=None)
        if rid == "BAD" else real(r, rid, **k),
    )  # fmt: skip
    ctx = SimpleNamespace(repo=repo, json=False, requested_agent="", cfg=None)
    for compact in (True, False):
        a = SimpleNamespace(id="T1", ids=["BAD"], compact=compact, history=False)
        assert CR.cmd_show(a, ctx) != 0


def _row(repo, *ids):
    out = records.show_many(repo, list(ids), compact=True)
    assert out.exit == 0
    return {r["id"]: r for r in out.data["item"]["items"]}


def test_eight_ids_give_eight_rows_with_what_is_really_unmet(repo):
    """Title, the needs that still stand in the way (a phase's too), why it cannot start and where
    it landed: what a check asked twenty commands for (AE-state-batch)."""
    run_cli(repo, "init")
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P1", {"title": "One", "needs": ["D1"], "needs_apply": "tasks"})
    log.append("task.added", "D1", {"title": "done one"})
    log.append("item.completed", "D1", {"sha": "a" * 40})
    log.append("task.added", "O1", {"title": "open one"})
    log.append("task.added", "A1", {"title": "abandoned one"})
    log.append("item.abandoned", "A1", {"reason": "no"})
    log.append(
        "task.added", "T1", {"title": "waits  for\nsome", "needs": ["D1", "O1"], "parent": "P1"}
    )
    log.append("task.added", "T2", {"title": "free", "needs": ["D1"]})
    log.append("task.added", "T3", {"title": "waits for a stranger", "needs": ["NO-SUCH"]})
    log.append("bug.found", "B1", {"summary": "a bug"})
    rows = _row(repo, "P1", "D1", "O1", "A1", "T1", "T2", "T3", "B1")
    assert len(rows) == 8 and all(r["found"] for r in rows.values())
    assert {i: r["unmet"] for i, r in rows.items() if i != "B1"} == {
        "P1": [], "D1": [], "O1": [], "A1": [], "T1": ["O1"], "T2": [], "T3": ["NO-SUCH"]}  # fmt: skip
    assert rows["T1"]["needs"] == ["D1", "O1"], "all of them, as before"
    assert "O1" in rows["T1"]["blocker"] and rows["T2"]["blocker"] == ""
    assert rows["D1"]["landed"] == "a" * 40 and rows["O1"]["landed"] == ""
    assert rows["O1"]["title"] == "open one" and rows["B1"]["title"] == "a bug"


@pytest.mark.parametrize(("ignored", "unmet"), [("true", []), ("false", ["O1"])])
def test_what_is_unmet_follows_the_projects_own_settings(repo, ignored, unmet):
    """As the blocker does: a document may be exempt from its phase's needs, or not."""
    run_cli(repo, "init")
    assert run_cli(repo, "config", "--set", "schedule.docs_ignore_phase_needs", ignored)[0] == 0
    log = EventLog(repo, "agent-test")
    log.append("task.added", "O1", {"title": "open one"})
    log.append("phase.added", "P1", {"title": "One", "needs": ["O1"], "needs_apply": "tasks"})
    log.append("task.added", "D1", {"title": "a page", "kind": "doc", "parent": "P1", "globs": ["docs/a.md"]})  # fmt: skip
    row = _row(repo, "D1")["D1"]
    assert row["unmet"] == unmet and bool(row["blocker"]) == bool(unmet)


def test_a_corrected_landing_commit_is_the_one_shown(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "agent-test")
    log.append("task.added", "D1", {"title": "done one"})
    log.append("worktree.merged", "D1", {"sha": "a" * 40, "landed_before": "b" * 40, "landed_after": "a" * 40})  # fmt: skip
    log.append("item.completed", "D1", {"sha": "c" * 40})
    assert _row(repo, "D1")["D1"]["landed"] == "c" * 40


def test_the_line_says_it_too_and_stays_one_line(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "agent-test")
    log.append("task.added", "O1", {"title": "open one"})
    log.append("task.added", "T1", {"title": "waits  for\nsome " + "long " * 60, "needs": ["O1"]})
    log.append("task.added", "D1", {"title": "done one"})
    log.append("item.completed", "D1", {"sha": "a" * 40})
    code, out, err = run_cli(repo, "show", "--compact", "T1", "D1", "NOPE")
    assert code == 0, err
    waits, done, nope = out.strip().splitlines()
    assert waits.startswith("T1 [task] open phase=- needs=O1 holder=- step=")
    assert " unmet=O1 " in waits and "blocker=" in waits and "waits for some" in waits
    assert len(waits) < 400
    assert "landed=aaaaaaaaaa " in done and "unmet=" not in done and done.endswith("done one")
    assert nope == "NOPE UNKNOWN"


def test_a_compact_row_asks_for_the_gates_once_and_not_for_the_whole_record(repo, monkeypatch):
    _queue(repo)
    asked, real = [], records.G.status
    monkeypatch.setattr(records.G, "status", lambda *a, **k: (asked.append(a[2]), real(*a, **k))[1])
    monkeypatch.setattr(records, "show", lambda *a, **k: pytest.fail("the whole record was built"))
    assert [r["step"] for r in _row(repo, "T1", "T2").values()] == ["research"] * 2
    assert asked == ["T1", "T2"]
