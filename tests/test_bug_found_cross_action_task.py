"""Be5b960e9fa: family ``bug found`` must not silently drop ``file-tasks``' task argument."""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server
from ddflow.surfaces.tools import family_schema


def test_bug_found_warns_when_file_tasks_task_argument_is_ignored(repo):
    """The member still runs, and the reply names the argument its action never read."""
    run_cli(repo, "init")

    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_bug",
                "arguments": {
                    "action": "found",
                    "id": "B-cross-action-task",
                    "summary": "the misplaced task argument must not disappear",
                    "task": "T-existing",
                },
            },
        }
    )

    result = reply["result"]
    text = "\n".join(block["text"] for block in result["content"])
    assert not result.get("isError"), text
    assert "`task`" in text and "not read" in text and "file_tasks" in text, text
    state = fold(EventLog(repo, "reader").read_all(), strict=False)
    assert state.bugs["B-cross-action-task"].fix_task == "fix-B-cross-action-task"
    assert "fix-B-cross-action-task" in state.items


@pytest.mark.parametrize(
    ("family", "args", "dropped"),
    [
        ("ddflow_bug", {"action": "found", "summary": "s", "task": "T1"}, "task"),
        (
            "ddflow_bug",
            {"action": "file_tasks", "id": "B1", "task": "T1", "severity": "high"},
            "severity",
        ),
        ("ddflow_bug", {"action": "fixed", "id": "B1", "no_task": True}, "no_task"),
        ("ddflow_memory", {"action": "similar", "text": "x", "sources": "rules"}, "sources"),
    ],
)
def test_family_route_warns_about_an_argument_only_another_action_reads(family, args, dropped):
    """Compatibility keeps the route; its warning says what the selected action did not read."""
    routed = family_schema.route(family, args)

    assert not isinstance(routed, str), routed
    assert f"`{dropped}`" in routed.warning, routed.warning
    assert "not read" in routed.warning, routed.warning
