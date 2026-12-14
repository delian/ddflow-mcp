"""Be5b960e9fa: family ``bug found`` must not silently drop ``file-tasks``' task argument."""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server
from ddflow.surfaces.tools import family_schema


def test_bug_found_refuses_file_tasks_task_argument_and_writes_nothing(repo):
    """A task binding belongs to file-tasks (or found's item), never to an ignored argument."""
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
    assert result.get("isError"), text
    assert "unknown argument(s): task" in text, text
    state = fold(EventLog(repo, "reader").read_all(), strict=False)
    assert "B-cross-action-task" not in state.bugs
    assert "fix-B-cross-action-task" not in state.items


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
def test_family_route_refuses_an_argument_only_another_action_reads(family, args, dropped):
    """The union advertises names; only the selected action's declaration makes them readable."""
    refusal = family_schema.route(family, args)

    assert isinstance(refusal, str), refusal
    assert refusal.startswith(f"{family} action={args['action']}")
    assert f"unknown argument(s): {dropped}" in refusal, refusal
