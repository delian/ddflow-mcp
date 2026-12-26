"""One dispatch contract on every surface: `--plan`, the plain command and the MCP view."""

from __future__ import annotations

import json

from conftest import run_cli


def test_plan_alias_and_view_family_share_the_same_contract(repo):
    """The plan's fingerprint names the lease window it was made in (now // lease.ttl_s), so the
    calls, each a process of its own, need one that does not end between them (B03dca7936a)."""
    window_s = 10**9
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(f"[lease]\nttl_s = {window_s}\n")
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    code, out, err = run_cli(repo, "--json", "dispatch", "--plan", agent="controller")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["schema"] == "dispatch@2"
    plain_code, plain_out, plain_err = run_cli(repo, "--json", "dispatch", agent="controller")
    assert plain_code == 0, plain_out + plain_err
    plain_body = json.loads(plain_out)

    def stable(payload):
        return {
            key: value
            for key, value in {
                **payload,
                "actions": [
                    {k: v for k, v in action.items() if k != "deadline_at"}
                    for action in payload["actions"]
                ],
            }.items()
            if key not in {"text", "retry_at"}
        }

    assert plain_body.keys() == body.keys()
    assert stable(plain_body) == stable(body)

    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "dispatch", "plan": True},
            },
        }
    )
    mcp = json.loads(response["result"]["content"][0]["text"])
    assert mcp["schema"] == "dispatch@2"
    assert len(mcp["actions"]) == len(body["actions"]) > 0
    for cli_action, mcp_action in zip(body["actions"], mcp["actions"], strict=True):
        for field in ("id", "mode", "lane", "item", "why", "evidence", "next_call"):
            assert cli_action[field] == mcp_action[field]
