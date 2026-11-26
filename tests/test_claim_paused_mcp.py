"""The MCP claim reply carries a paused item's note, as the CLI claim does (DX-claim-paused-mcp).

B-hy-stop-protocol shows the note first in the brief and in the CLI claim (text and --json), but
the claim tool's payload left `paused` out, so an agent claiming over MCP without reading a brief
never saw what the previous lane left behind.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from conftest import run_cli

from ddflow.surfaces.mcp import Server

AGENT, OTHER = "lane-a", "lane-b"
NOTE = "tests pass, next: wire the CLI"


def _git(tree, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _paused(repo: Path) -> None:
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    code, out, err = run_cli(repo, "--agent", AGENT, "--json", "claim", "T1")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("x = 1\n")
    assert run_cli(repo, "--agent", AGENT, "pause", "T1", "--note", NOTE)[0] == 0


def _mcp_claim(repo: Path) -> dict:
    reply = Server(repo, called_from=repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_claim", "arguments": {"id": "T1", "as_agent": OTHER}},
        }
    )
    return json.loads(reply["result"]["content"][0]["text"])


def test_an_mcp_claim_of_a_paused_item_returns_its_note(repo):
    _paused(repo)
    body = _mcp_claim(repo)
    assert body["item"] == "T1" and body["holder"] == OTHER, body
    assert NOTE in body["paused"]["note"], body


def test_an_mcp_claim_of_a_fresh_item_carries_no_paused_block(repo):
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    body = _mcp_claim(repo)
    assert body["item"] == "T1" and not body.get("paused"), body
