"""Be5b960e9fa: family ``bug found`` must not silently drop ``file-tasks``' task argument."""

from __future__ import annotations

from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server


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
    assert "task" in text and "file-tasks" in text, text
    state = fold(EventLog(repo, "reader").read_all(), strict=False)
    assert "B-cross-action-task" not in state.bugs
    assert "fix-B-cross-action-task" not in state.items
