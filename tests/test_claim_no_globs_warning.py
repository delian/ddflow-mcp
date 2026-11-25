"""B0a92facd3a: an unprotected claim says how to add globs on every surface."""

from __future__ import annotations

import json

from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.surfaces.mcp import Server


def _task_without_globs(repo) -> None:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture")


def test_claim_without_globs_warns_with_the_add_globs_command(repo):
    _task_without_globs(repo)

    out = LC.claim(repo, "T1", agent="worker", no_worktree=True)

    assert out.ok, out.reason
    warnings = out.data["glob_warnings"]
    assert len(warnings) == 1
    assert "commit hook refuses" in warnings[0]
    assert "ddflow --agent worker update T1 --add-globs" in warnings[0]


def test_no_globs_warning_reaches_cli_and_mcp(repo):
    _task_without_globs(repo)

    code, cli_out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="worker")
    assert code == 0, cli_out + err
    assert cli_out.count("warning:") == 1
    assert "ddflow --agent worker update T1 --add-globs" in cli_out

    LC.release(repo, "T1", agent="worker")
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_claim",
                "arguments": {"id": "T1", "no_worktree": True, "as_agent": "worker"},
            },
        }
    )
    claim = json.loads(reply["result"]["content"][0]["text"])
    assert "ddflow --agent worker update T1 --add-globs" in claim["glob_warnings"][0]
