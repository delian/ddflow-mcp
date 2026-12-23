"""`ddflow metrics queue`: the controller's statistics in one bounded read (AA-queue-stats)."""

from __future__ import annotations

import json

from conftest import run_cli
from helpers import tool_json

from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server


def _ok(repo, *args):
    code, out, err = run_cli(repo, *args)
    assert code == 0, (args, out, err)
    return out


def _task(log, ident, phase="", **data):
    log.append(
        "task.added",
        ident,
        {"title": f"{ident} fixture", "parent": phase, "globs": [f"{ident}.py"], **data},
    )


def _seed(repo):
    """P1: A <- B <- C (chain of 3), one done, one abandoned. P2: one done, one open.
    P3: complete. Seeded as events, not one CLI process per record: a loaded host takes
    seconds to start each."""
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    for p in ("P1", "P2", "P3"):
        log.append("phase.added", p, {"title": f"phase {p}"})
    _task(log, "A", "P1", priority=10, tags=["wave:1"])
    _task(log, "B", "P1", needs=["A"], priority=10, tags=["wave1"])
    _task(log, "C", "P1", needs=["B"], priority=50, tags=["wave:2"])
    _task(log, "D", "P1", tags=["wave1"])
    for ident, phase in (("E", "P1"), ("F", "P2"), ("G", "P2"), ("H", "P3")):
        _task(log, ident, phase)
    for ident in ("D", "F", "H", "P3"):
        log.append("item.completed", ident, {})
    log.append("item.abandoned", "E", {"reason": "not needed"})
    log.append("bug.found", "K1", {"summary": "first crash", "severity": "high"})
    log.append("bug.found", "K2", {"summary": "second leak", "severity": "low"})
    # named by the [ids].fix_task template, so it is K2's fix task
    _task(log, "fix-K2")


def _queue(repo, *extra):
    out = _ok(repo, "--json", "metrics", "queue", *extra)
    return json.loads(out)["metrics"]


def test_tasks_and_bugs_by_state(repo):
    _seed(repo)
    m = _queue(repo, "--full")
    # fix-K2 covers K2, so only K1 has no fix task
    assert m["tasks"]["done"] == 3
    assert m["tasks"]["abandoned"] == 1
    assert m["tasks"]["total"] == sum(v for k, v in m["tasks"].items() if k != "total")
    assert m["bugs"]["open"] == 2 and m["bugs"]["total"] == 2
    assert m["bugs"]["open_by_severity"]["high"] == 1
    assert m["bugs"]["open_by_severity"]["low"] == 1
    assert m["bugs"]["open_without_fix_task"] == 1
    assert m["bugs"]["without_fix_task"] == ["K1"]


def test_phases_most_open_first_and_nearest(repo):
    _seed(repo)
    p = _queue(repo, "--full")["phases"]
    assert p["total"] == 3 and p["done"] == 1
    rows = [r for r in p["rows"] if r["id"] in ("P1", "P2")]
    assert [(r["id"], r["open"], r["done"], r["abandoned"]) for r in rows] == [
        ("P1", 3, 1, 1),
        ("P2", 1, 1, 0),
    ]
    assert p["closed"] == ["P3"]
    assert [r["id"] for r in p["nearest"]] == ["P2", "P1"]


def test_priority_waves_and_chain(repo):
    _seed(repo)
    m = _queue(repo, "--full", "--phase", "P1")
    by_priority = {r["priority"]: r["open"] for r in m["priority"]}
    assert by_priority == {10: 2, 50: 1}
    waves = {r["wave"]: r for r in m["waves"]}
    assert (waves[1]["open"], waves[1]["done"]) == (2, 1)
    assert waves[1]["spellings"] == ["wave1", "wave:1"]
    assert waves[2]["open"] == 1
    assert m["chain"]["ids"] == ["A", "B", "C"] and m["chain"]["length"] == 3


def test_phase_narrows_tasks(repo):
    _seed(repo)
    m = _queue(repo, "--phase", "P2")
    assert m["tasks"]["total"] == 2
    assert [r["id"] for r in m["phases"]["rows"]] == ["P2"]


def test_changes_since(repo):
    _seed(repo)
    m = _queue(repo, "--full")
    c = m["changes"]
    assert set(c["completed"]) == {"D", "F", "H", "P3"}
    assert set(c["bugs_filed"]) == {"K1", "K2"}
    assert c["counts"]["completed"] == 4 and c["counts"]["bugs_filed"] == 2
    assert c["counts"]["added"] == 9
    code, _out, err = run_cli(repo, "metrics", "queue", "--since", "2099-01-01")
    assert code != 0 and "future" in (_out + err)


def test_an_empty_queue_answers(repo):
    _ok(repo, "init")
    m = _queue(repo)
    assert m["tasks"]["total"] == 0 and m["chain"]["length"] == 0
    assert "Tasks: 0" in _ok(repo, "metrics", "queue")


def test_bounded_by_default_and_full_lifts(repo):
    _seed(repo)
    _ok(repo, "config", "delta.rows", "1")
    _ok(repo, "config", "delta.data_rows", "1")
    short = _ok(repo, "metrics", "queue")
    full = _ok(repo, "metrics", "queue", "--full")
    assert "--full" in short and len(short.splitlines()) < len(full.splitlines())
    m = _queue(repo)
    assert (
        len(m["phases"]["rows"]) == 1 and m["phases"]["rows_more"] == 1
    )  # P3 is closed, not a row
    assert m["changes"]["counts"]["completed"] == 4  # counts are never cut


def test_text_names_every_part(repo):
    _seed(repo)
    text = _ok(repo, "metrics", "queue")
    for head in (
        "Tasks:",
        "Bugs:",
        "Phases:",
        "Open by priority:",
        "Waves:",
        "Longest open chain:",
        "Since ",
    ):
        assert head in text, text


def test_mcp_answers_the_same_figures(repo):
    _seed(repo)
    server = Server(repo, called_from=repo)
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "metrics", "view": "queue", "full": True},
            },
        }
    )
    got = tool_json(reply["result"])
    cli = _queue(repo, "--full")
    for key in ("tasks", "bugs", "phases", "priority", "waves", "chain"):
        assert got["metrics"][key] == cli[key], key


def test_a_padded_severity_sorts_where_it_is_counted(repo):
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    log.append("bug.found", "Z-low", {"summary": "one", "severity": "low"})
    log.append("bug.found", "Z-padded", {"summary": "two", "severity": " High "})
    bugs = _queue(repo, "--full")["bugs"]
    assert bugs["open_by_severity"]["high"] == 1
    assert bugs["without_fix_task"] == ["Z-padded", "Z-low"]


def test_a_report_against_another_bugs_fix_task_has_no_fix_task(repo):
    """A bug linked to a live task that fixes a different bug stays open when that task
    completes, so it is listed as lacking a fix task."""
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    _task(log, "fix-K1")
    log.append("bug.found", "K1", {"summary": "one", "fix_task": "fix-K1"})
    log.append("bug.found", "K2", {"summary": "two", "fix_task": "fix-K1"})
    assert _queue(repo, "--full")["bugs"]["without_fix_task"] == ["K2"]


def test_abandoned_work_is_not_in_the_open_chain(repo):
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    _task(log, "A")
    _task(log, "B", needs=["A"])
    _task(log, "C")
    for ident in ("B", "A"):
        log.append("item.abandoned", ident, {"reason": "not needed"})
    assert _queue(repo, "--full")["chain"]["ids"] == ["C"]
    log.append("item.abandoned", "C", {"reason": "not needed"})
    assert _queue(repo, "--full")["chain"] == {"length": 0, "ids": [], "reason": ""}


def test_zero_rows_prints_headlines_only(repo):
    _seed(repo)
    _ok(repo, "config", "delta.rows", "0")
    text = _ok(repo, "metrics", "queue")
    assert not [ln for ln in text.splitlines() if ln.startswith("  +")], text
    assert "  completed:" not in text and "  P1:" not in text


def test_phase_keeps_its_own_bugs_by_item_or_fix_task(repo):
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    for p in ("P1", "P2"):
        log.append("phase.added", p, {"title": f"phase {p}"})
    _task(log, "A", "P1")
    _task(log, "B", "P2")
    _task(log, "fix-K3", "P1")
    log.append("bug.found", "K1", {"summary": "found in P1", "severity": "high", "item": "A"})
    log.append("bug.found", "K2", {"summary": "found in P2", "severity": "low", "item": "B"})
    log.append("bug.found", "K3", {"summary": "fixed in P1", "fix_task": "fix-K3"})
    bugs = _queue(repo, "--full", "--phase", "P1")["bugs"]
    assert (bugs["total"], bugs["open"]) == (2, 2)
    assert bugs["open_by_severity"]["high"] == 1 and bugs["open_by_severity"]["low"] == 0
    assert bugs["without_fix_task"] == ["K1"]


def test_a_long_chain_is_bounded_in_json_and_counted(repo):
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    _task(log, "A")
    _task(log, "B", needs=["A"])
    _task(log, "C", needs=["B"])
    _ok(repo, "config", "delta.data_rows", "2")
    chain = _queue(repo)["chain"]
    assert (chain["length"], chain["ids"], chain["ids_more"]) == (3, ["A", "B"], 1)
    full = _queue(repo, "--full")["chain"]
    assert full["ids"] == ["A", "B", "C"] and "ids_more" not in full
    assert "A -> B -> C" in _ok(repo, "metrics", "queue")  # the text has its own limit


def test_phase_keeps_a_bug_known_only_by_its_fix_tasks_name(repo):
    """No `item` and no `fix_task` link: the phase's `fix-<bug>` task still makes it the
    phase's bug, open or finished."""
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    log.append("phase.added", "P1", {"title": "phase P1"})
    log.append("bug.found", "K1", {"summary": "one"})
    log.append("bug.found", "K2", {"summary": "two"})
    _task(log, "fix-K1", "P1")
    _task(log, "fix-K2", "P1")
    log.append("item.completed", "fix-K2", {})
    log.append("bug.fixed", "K2", {"regression_test": "t"})
    bugs = _queue(repo, "--full", "--phase", "P1")["bugs"]
    assert (bugs["total"], bugs["open"], bugs["fixed"]) == (2, 1, 1)
    assert bugs["without_fix_task"] == []


def test_text_and_json_limits_are_independent(repo):
    _seed(repo)
    _ok(repo, "config", "delta.rows", "5")
    _ok(repo, "config", "delta.data_rows", "1")
    text = _ok(repo, "metrics", "queue")
    assert "  P1: 3/1/1" in text and "  P2: 1/1/0" in text, text
    assert len(_queue(repo)["phases"]["rows"]) == 1


def test_phase_narrows_the_changes_and_refuses_a_task(repo):
    _seed(repo)
    m = _queue(repo, "--full", "--phase", "P2")
    assert m["changes"]["completed"] == ["F"]
    assert m["changes"]["added"] == ["F", "G"]
    assert m["changes"]["bugs_filed"] == []
    assert m["changes"]["since"].startswith("20") and m["changes"]["since"].endswith("Z")
    code, out, err = run_cli(repo, "metrics", "queue", "--phase", "A")
    assert code != 0 and "not a phase" in out + err


def test_locked_output_stays_bounded_when_data_rows_is_zero(repo):
    """[output].allow_full = false: neither `data_rows = 0` nor --full lifts the cut."""
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    ids = [f"T{n:02d}" for n in range(14)]
    for ident in ids:
        _task(log, ident)
    _ok(repo, "config", "delta.data_rows", "0")
    assert len(_queue(repo)["changes"]["added"]) == 14  # 0 lifts while full output is allowed
    _ok(repo, "config", "output.allow_full", "false")
    changes = _queue(repo, "--full")["changes"]
    assert (len(changes["added"]), changes["added_more"]) == (10, 4)


def test_an_open_bug_whose_fix_task_is_done_has_no_open_fix_task(repo):
    """A reopened bug keeps its link to the finished task; nothing queued will fix it."""
    _ok(repo, "init")
    log = EventLog(repo, "seeder")
    _task(log, "fix-K1")
    log.append("bug.found", "K1", {"summary": "one", "fix_task": "fix-K1"})
    assert _queue(repo)["bugs"]["without_fix_task"] == []
    log.append("item.completed", "fix-K1", {})
    assert _queue(repo)["bugs"]["without_fix_task"] == ["K1"]
