"""`ddflow harness doctor` goes past 'the file names ddflow': the registered server must be
startable, and an agent that starts a project server only once the user enables it says so
(B-cursor-mcp-tools-missing: Cursor listed no ddflow tools though .cursor/mcp.json named it)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ddflow.api import harness_view
from ddflow.services import harnessreg

LOCAL = Path(".ddflow") / "harnesses.d"
DESC = """id = "acmex"
rank = 99
family = "claude-code"
delta = "acmex.md"
[mcp]
path = ".acmex.json"
shape = "mcpServers"
{mcp}
[verified]
date = "2026-11-11"
sources = ["https://example.com"]
"""


def _doctor(repo, command: str, mcp_extra: str = ""):
    (repo / LOCAL).mkdir(parents=True, exist_ok=True)
    (repo / LOCAL / "acmex.toml").write_text(DESC.format(mcp=mcp_extra), encoding="utf-8")
    entry = {"command": command, "args": ["-m", "ddflow.surfaces.mcp"]}
    (repo / ".acmex.json").write_text(json.dumps({"mcpServers": {"ddflow": entry}}))
    return harness_view(repo, what="doctor", id="acmex")


def test_a_registered_command_that_does_not_exist_is_a_finding(repo):
    out = _doctor(repo, str(repo / "no-such-venv" / "bin" / "python3"))
    found = [f for f in out.data["findings"] if f["area"] == "mcp"]
    assert len(found) == 1 and "cannot be started" in found[0]["what"]


def test_a_startable_command_is_not_a_finding(repo):
    out = _doctor(repo, sys.executable)
    assert [f for f in out.data["findings"] if f["area"] == "mcp"] == []


def test_an_approval_step_is_listed_apart_not_failed(repo):
    out = _doctor(repo, sys.executable, 'approve_hint = "enable ddflow in the agent settings"')
    assert out.data["findings"] == []
    assert out.data["mcp_approval_unverified"] == {"acmex": "enable ddflow in the agent settings"}
    assert "enable ddflow in the agent settings" in out.data["message"]


def test_no_hint_no_approval_note(repo):
    out = _doctor(repo, sys.executable)
    assert out.data["mcp_approval_unverified"] == {}


def test_cursor_declares_its_approval_step():
    cursor = next(h for h in harnessreg.load() if h.id == "cursor")
    assert "ddflow" in cursor.mcp.approve_hint


def test_cursor_doctor_reports_a_dead_command_and_the_approval_step(repo):
    (repo / ".cursor").mkdir()
    entry = {"command": str(repo / "gone" / "python3"), "args": ["-m", "ddflow.surfaces.mcp"]}
    (repo / ".cursor/mcp.json").write_text(json.dumps({"mcpServers": {"ddflow": entry}}))
    out = harness_view(repo, what="doctor", id="cursor")
    assert any("cannot be started" in f["what"] for f in out.data["findings"] if f["area"] == "mcp")
    assert "cursor" in out.data["mcp_approval_unverified"]


def test_the_entry_adopt_writes_for_cursor_starts_and_lists_ddflow_brief(repo):
    """The exact command, args and env `.cursor/mcp.json` gets are launched: initialize then
    tools/list over stdio must name ddflow_brief, and doctor finds nothing wrong with the entry."""
    import os
    import subprocess

    from conftest import run_cli

    assert run_cli(repo, "adopt", "--agents", "cursor")[0] == 0
    entry = json.loads((repo / ".cursor/mcp.json").read_text())["mcpServers"]["ddflow"]
    out = harness_view(repo, what="doctor", id="cursor")
    assert [f for f in out.data["findings"] if f["area"] == "mcp"] == []
    env = {**os.environ, **entry.get("env", {})}
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "Cursor", "version": "1.0.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    done = subprocess.run(
        [entry["command"], *entry.get("args", [])],
        input="".join(json.dumps(m) + "\n" for m in msgs),
        capture_output=True,
        text=True,
        timeout=120,
        cwd=repo,
        env=env,
        check=False,
    )
    replies = [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]
    tools = next(r for r in replies if r.get("id") == 2)["result"]["tools"]
    assert "ddflow_brief" in {t["name"] for t in tools}


def _mcp_findings(repo, harness: str):
    out = harness_view(repo, what="doctor", id=harness)
    return [f for f in out.data["findings"] if f["area"] == "mcp"]


def test_a_dead_command_is_found_in_a_toml_config_too(repo):
    (repo / ".codex").mkdir()
    (repo / ".codex/config.toml").write_text(
        f'[mcp_servers.ddflow]\ncommand = "{repo}/gone/python3"\nargs = ["-m", "x"]\n'
    )
    assert any("cannot be started" in f["what"] for f in _mcp_findings(repo, "codex"))


def test_an_entry_with_no_command_and_no_url_is_a_finding(repo):
    for entry in ({}, {"command": ""}, {"command": 5}, None):
        out = _doctor_entry(repo, entry)
        assert any("neither a command" in f["what"] for f in out), entry


def test_a_remote_entry_is_not_a_finding(repo):
    assert _doctor_entry(repo, {"url": "https://example.com/mcp"}) == []


def _doctor_entry(repo, entry):
    (repo / LOCAL).mkdir(parents=True, exist_ok=True)
    (repo / LOCAL / "acmex.toml").write_text(DESC.format(mcp=""), encoding="utf-8")
    (repo / ".acmex.json").write_text(json.dumps({"mcpServers": {"ddflow": entry}}))
    out = harness_view(repo, what="doctor", id="acmex")
    return [f for f in out.data["findings"] if f["area"] == "mcp"]


def test_a_cordis_row_with_a_dead_command_is_a_finding_a_live_one_is_not(repo):
    from ddflow.services import mcpconfig as MC

    rel = ".ddflow/harness/dsh.cordis.yml"
    for cmd, bad in ((str(repo / "gone" / "python3"), True), (sys.executable, False)):
        MC.register(
            repo / rel,
            MC.SHAPE_CORDIS_PATCH,
            "ddflow",
            {"command": cmd, "args": ["-m", "x"]},
            rel=rel,
        )
        found = _mcp_findings(repo, "dsh")
        assert any("cannot be started" in f["what"] for f in found) is bad
