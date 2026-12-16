"""The named API/CLI/MCP input record behind ``task add`` (B179)."""

from __future__ import annotations

import inspect
from pathlib import Path

from conftest import run_cli

from ddflow.api import items as A
from ddflow.infra.log import EventLog


def test_task_add_uses_one_named_draft_without_changing_the_event_payload(repo: Path) -> None:
    run_cli(repo, "init")

    signature = inspect.signature(A.task_add)
    assert tuple(signature.parameters) == ("repo", "draft", "agent", "legacy")
    draft = A.TaskDraft(
        "T-named",
        title="named input record",
        parent="P",
        needs="N",
        globs="src/**/*.py,tests/**/*.py",
        body="body",
        tags="tag-a,tag-b",
        priority=7,
        resources="gpu:2",
        kind="doc",
        line="",
        readd=True,
        allow_unknown_needs=True,
    )
    # The parent is a real task; an existing parent passes the same validation as before.
    A.task_add(repo, A.TaskDraft("P", title="parent", kind="doc"))
    out = A.task_add(repo, draft)

    assert out.exit == 0, out.reason
    event = EventLog(repo, "operator").read_all()[-1]
    assert event.kind == "task.added"
    assert event.subject == "T-named"
    # beside the draft's fields, the writer records the commit it was written against
    assert set(event.data.pop("written_at")) == {"base", "sha"}  # INT-written-at
    assert event.data == {
        "title": "named input record",
        "parent": "P",
        "needs": ["N"],
        "globs": ["src/**/*.py", "tests/**/*.py"],
        "body": "body",
        "tags": ["tag-a", "tag-b"],
        "priority": 7,
        "resources": ["gpu:2"],
        "kind": "doc",
        "line": "",
    }
