"""B8be6c39eaf: task lists expose the stored priority without changing list order.

JSON carries the value unconditionally; human text adds its numeric column only on request.
The compatibility tag stays ``list@1`` because the row field is additive, and the text-only
selector stays out of the bounded MCP input schema.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import view_read
from ddflow.surfaces.mcp import TOOLS
from ddflow.surfaces.registry import schema_version

HUGE = 2**31 + 7
PRIORITIES = {"T-zero": 0, "T-huge": HUGE, "T-default": 100}


def _seed(repo: Path) -> None:
    assert run_cli(repo, "init")[0] == 0
    for tid, title, priority in (
        ("T-zero", "zero", 0),
        ("T-huge", "huge", HUGE),
        ("T-default", "default", None),
    ):
        argv = ["task", "add", tid, "--title", title]
        if priority is not None:
            argv += ["--priority", str(priority)]
        code, out, err = run_cli(repo, *argv)
        assert code == 0, (argv, out, err)


def _json_rows(repo: Path, *argv: str) -> dict:
    code, out, err = run_cli(repo, "--json", *argv)
    assert code == 0, (argv, out, err)
    return json.loads(out)


def _task_lines(out: str) -> dict[str, list[str]]:
    return {
        parts[0]: parts
        for line in out.splitlines()
        if line.startswith("  T-") and (parts := line.split())
    }


def test_b8be6c39eaf_json_task_rows_carry_priority(repo):
    _seed(repo)
    body = _json_rows(repo, "list", "task")

    assert body["schema"] == "list@1"
    assert schema_version("list") == 1, "an additive row field must not bump the result schema"
    assert [r["id"] for r in body["rows"]] == ["T-default", "T-huge", "T-zero"], (
        "list order is newest-change-first, not priority or scheduler order"
    )
    assert {r["id"]: r["priority"] for r in body["rows"]} == PRIORITIES
    assert all(type(r["priority"]) is int for r in body["rows"])

    shown = _json_rows(repo, "show", "T-default")
    assert shown["priority"] == 100, "missing CLI input takes the standard Item default"
    assert view_read(repo, "task").data["rows"] == body["rows"], "MCP and CLI share the rows"


def test_b8be6c39eaf_text_priority_column_is_opt_in(repo):
    _seed(repo)
    code, plain, err = run_cli(repo, "list", "task")
    assert code == 0, err
    plain_rows = _task_lines(plain)
    assert [plain_rows[tid][2] for tid in PRIORITIES] == ["zero", "huge", "default"], (
        "without the flag the title still follows state; no fake priority column appears"
    )

    code, text, err = run_cli(repo, "list", "task", "--priority")
    assert code == 0, err
    rows = _task_lines(text)
    assert {tid: int(parts[2]) for tid, parts in rows.items()} == PRIORITIES
    assert {tid: parts[3] for tid, parts in rows.items()} == {
        "T-zero": "zero",
        "T-huge": "huge",
        "T-default": "default",
    }

    code, alias, err = run_cli(repo, "task", "list", "--priority")
    assert code == 0 and alias == text, err
    assert (
        _json_rows(repo, "list", "task", "--priority")["rows"]
        == _json_rows(repo, "list", "task")["rows"]
    ), "the text selector neither filters nor changes the JSON projection"


def test_non_item_rows_do_not_invent_a_priority(repo):
    _seed(repo)
    assert run_cli(repo, "bug", "found", "--id", "B1", "--summary", "b", "--no-task")[0] == 0
    assert (
        run_cli(
            repo,
            "research",
            "add",
            "--id",
            "R1",
            "--question",
            "q",
            "--verdict",
            "CONFIRMED",
            "--probe",
            "p",
        )[0]
        == 0
    )
    for kind in ("bug", "research"):
        assert all("priority" not in row for row in _json_rows(repo, "list", kind)["rows"])


def test_priority_help_is_cli_only_and_the_mcp_input_stays_lean(repo):
    code, out, err = run_cli(repo, "task", "list", "--help")
    assert code == 0 and "--priority" in out, err
    assert "JSON" in out
    assert "priority" not in TOOLS["ddflow_list"]["properties"]
