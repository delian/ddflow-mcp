"""P-agent-parity.mcp-compat: the server against each recorded client handshake.

Claude sends `server/discover` (never `initialize`) and names itself and its capabilities in
the `_meta` of every request. What the server learns from that (clientInfo, roots,
elicitation) must be the same as what a legacy `initialize` teaches it, and an unknown
method must be answered, not left hanging.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ddflow.surfaces import mcp_protocol as P
from ddflow.surfaces.mcp import Server

FIXTURES = Path(__file__).parent / "fixtures" / "mcp_handshakes"
RECORDED = sorted(FIXTURES.glob("*.json"))
CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
REPLAYED = ("server/discover", "tools/list", "prompts/list")


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def _load(path):
    return json.loads(path.read_text())


def test_there_is_a_recorded_handshake_per_client():
    names = {_load(p)["_meta"]["client"] for p in RECORDED}
    assert {"claude-code", "dsh-mcp-client"} <= names
    for p in RECORDED:
        assert _load(p)["_meta"]["recorded"] is True


@pytest.mark.parametrize("path", RECORDED, ids=lambda p: p.stem)
def test_recorded_handshake_is_answered_and_learned(repo, path):
    rec = _load(path)
    srv = Server(repo, agent="compat")
    first = rec["requests"][0]
    assert first["method"] == "server/discover", "a modern client discovers before anything"
    for msg in rec["requests"]:
        if msg["method"] not in REPLAYED:
            continue
        reply = srv.handle(msg)
        assert reply is not None and "result" in reply, (msg["method"], reply)
        assert reply["result"]["resultType"] == "complete"
    want = first["params"]["_meta"][CLIENT_INFO]["name"]
    assert srv.client_info.get("name") == want
    caps = first["params"]["_meta"][P.META_CLIENT_CAPS]
    assert srv.client_caps == caps


def test_claude_offers_roots_and_elicitation_and_no_sampling(repo):
    rec = _load(FIXTURES / "claude-code.json")
    srv = Server(repo, agent="compat")
    srv.handle(rec["requests"][0])
    assert srv.can_elicit() is True
    assert srv.offers("roots") is True
    assert srv.offers("sampling") is False


def test_a_client_without_elicitation_gets_the_text_fallback(repo):
    rec = _load(FIXTURES / "dsh-mcp-client.json")
    srv = Server(repo, agent="compat")
    srv.handle(rec["requests"][0])
    assert srv.can_elicit() is False
    assert srv.ask_operator("tools/call", {"name": "x"}, "Continue?") is None


def test_ask_operator_builds_an_elicitation_where_offered(repo):
    rec = _load(FIXTURES / "claude-code.json")
    srv = Server(repo, agent="compat")
    srv.handle(rec["requests"][0])
    params = {"name": "ddflow_brief", "_meta": rec["requests"][0]["params"]["_meta"]}
    out = srv.ask_operator("tools/call", params, "Continue past the quota?")
    assert out["resultType"] == "input_required"
    (req,) = out["inputRequests"].values()
    assert req["method"] == "elicitation/create"
    assert req["params"]["message"] == "Continue past the quota?"
    assert out["requestState"]


def test_legacy_initialize_teaches_the_same_fields(repo):
    srv = Server(repo, agent="compat")
    srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "clientInfo": {"name": "old", "version": "1"},
                "capabilities": {"roots": {}, "elicitation": {}},
            },
        }
    )
    assert srv.client_info["name"] == "old"
    assert srv.can_elicit() is True


def test_the_client_is_recorded_once_per_name_and_version(repo):
    (repo / ".ddflow").mkdir()  # an adopted repository; an unadopted one is left untouched
    rec = _load(FIXTURES / "claude-code.json")
    srv = Server(repo, agent="compat")
    for _ in range(3):
        srv.handle(rec["requests"][0])
    lines = (repo / ".ddflow" / "local" / "mcp_clients.jsonl").read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["name"] == "claude-code" and row["version"] == "2.1.318"
    assert row["capabilities"]["elicitation"]


@pytest.mark.parametrize("modern", [True, False])
def test_an_unknown_method_is_refused_not_hung(repo, modern):
    msg = {"jsonrpc": "2.0", "id": 7, "method": "sampling/whatever", "params": {}}
    if modern:
        msg["params"]["_meta"] = {P.META_VERSION: P.MODERN_PROTOCOLS[0], P.META_CLIENT_CAPS: {}}
    reply = Server(repo, agent="compat").handle(msg)
    assert reply["error"]["code"] == -32601


def test_a_handshake_in_an_unadopted_repository_records_nothing(repo):
    rec = _load(FIXTURES / "claude-code.json")
    Server(repo, agent="compat").handle(rec["requests"][0])
    assert not (repo / ".ddflow").exists()
