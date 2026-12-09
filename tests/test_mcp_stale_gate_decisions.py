"""Stale MCP gate decisions must use the checkout's current rule engine."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.surfaces import mcp_codeskew as CS
from ddflow.surfaces.mcp import Server


def _call(srv: Server, name: str, arguments: dict) -> dict:
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"as_agent": "me", **arguments}},
        }
    )
    return reply["result"]


@pytest.mark.parametrize("name", ["ddflow_complete", "ddflow_merge"])
def test_gate_writing_call_on_stale_server_runs_fresh_process(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root = tmp_path / "pkg"
    root.mkdir()
    gate = root / "gate.py"
    gate.write_text("RULE = 'old'\n", encoding="utf-8")
    monkeypatch.setattr(CS, "_START", {})
    CS.arm(root)
    gate.write_text("RULE = 'current'\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fresh(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        calls.append(argv)
        return 3, '{"result": "fresh-current-rule"}', ""

    monkeypatch.setattr(CS, "fresh_cli", fresh)

    arguments = {"id": "T1"}
    if name == "ddflow_complete":
        arguments["check"] = True
    res = _call(Server(repo), name, arguments)
    text = "\n".join(c["text"] for c in res["content"])
    assert "fresh-current-rule" in text
    assert calls
    assert "-c" in calls[0] and "sys.path.insert" in calls[0][2]
    assert "--repo" in calls[0] and str(repo) in calls[0]
    assert "--agent" in calls[0] and "me" in calls[0]
    assert "T1" in calls[0]
    if name == "ddflow_complete":
        assert "--check" in calls[0]


def test_stale_gate_fresh_process_unavailable_is_error(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pkg"
    root.mkdir()
    gate = root / "gate.py"
    gate.write_text("RULE = 'old'\n", encoding="utf-8")
    monkeypatch.setattr(CS, "_START", {})
    CS.arm(root)
    gate.write_text("RULE = 'current'\n", encoding="utf-8")
    monkeypatch.setattr(
        CS, "fresh_cli", lambda argv, timeout_s: (2, "", "fresh process unavailable")
    )

    res = _call(Server(repo), "ddflow_complete", {"id": "T1", "check": True})
    assert res["isError"] is True
    assert res["_meta"]["exit"] == 2
    assert res["_meta"]["unavailable"] is True
    assert "fresh process unavailable" in res["content"][0]["text"]


def test_fresh_cli_smoke_runs_checkout_code(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import run_cli

    assert run_cli(repo, "init")[0] == 0
    monkeypatch.setattr(CS, "_START", {})
    argv = CS._cli_argv(
        "ddflow_complete",
        repo,
        "me",
        {"id": "missing-stale-check", "check": True},
    )
    assert str(CS.package_root().parent) in argv[2]
    assert "--check" in argv
    assert "missing-stale-check" in argv
    code, stdout, stderr = CS.fresh_cli(argv, timeout_s=30)
    text = stdout + stderr
    assert code == 2
    assert "missing-stale-check" in text
