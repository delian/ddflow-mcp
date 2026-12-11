"""`ddflow workflow state` on a real log: it must run, and say what the queue holds."""

from __future__ import annotations

import json

from conftest import run_cli


def _task(repo, tid, *extra):
    code, out, err = run_cli(
        repo, "task", "add", tid, "--title", f"title {tid}", "--globs", f"{tid}.py", *extra
    )
    assert code == 0, out + err


def test_state_reports_queue_and_diagram_as_json(repo):
    _task(repo, "T1")
    _task(repo, "T2", "--needs", "T1")
    code, out, err = run_cli(repo, "--json", "workflow", "state")
    assert code == 0, out + err
    o = json.loads(out)
    assert [t["id"] for t in o["task_queue"]["ready"]] == ["T1"]
    assert o["task_queue"]["blocked"][0]["id"] == "T2"
    assert "held_by_cap" not in o["task_queue"]
    assert o["workflow_diagram"].startswith("flowchart LR")
    assert o["project"]["tasks"].get("open") == 2


def test_state_distinguishes_the_capacity_hold_from_a_dependency(repo):
    code, out, err = run_cli(repo, "init")
    assert code == 0, out + err
    local = repo / ".ddflow" / "local" / "config.toml"
    local.parent.mkdir(exist_ok=True)
    local.write_text(
        '[schedule]\nparallel = "fixed"\nmax_parallel_tasks = 1\nmax_parallel_min = 1\n'
    )
    _task(repo, "T1")
    _task(repo, "T2")
    _task(repo, "T3", "--needs", "T1")
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="fixture-a")
    assert code == 0, out + err

    code, out, err = run_cli(repo, "--json", "workflow", "state")
    assert code == 0, out + err
    overview = json.loads(out)
    queue = overview["task_queue"]
    assert queue["blocked"] == [{"id": "T3", "reason": "deps", "waiting_on": ["T1"]}]
    assert queue["blocked_total"] == overview["blockers"]["count"] == 1
    [held] = queue["held_by_cap"]
    assert held["id"] == "T2"
    assert "waiting_on" not in held
    assert overview["blockers"]["capped"] == 1

    code, out, err = run_cli(repo, "workflow", "state")
    assert code == 0, out + err
    assert (
        "## Held by the cap (1)\n"
        "  - T2: title T2\n"
        "## Blocked (1)\n"
        "  - T3: deps T1\n"
        "## Open bugs (0)\n"
    ) in out


def test_state_prose_lists_names_and_open_bugs(repo):
    _task(repo, "T1")
    run_cli(
        repo,
        "bug",
        "found",
        "--new",
        "--summary",
        "it breaks",
        "--severity",
        "high",
        "--title",
        "Breaks",
    )
    code, out, err = run_cli(repo, "workflow", "state")
    assert code == 0, out + err
    assert "T1: title T1" in out and "Breaks" in out and "mermaid" in out
