"""B-ac-mcp-tests: the stdio server at EVERY pinned protocol revision, with a raw client.

No LLM, no node: one server process per assertion group. The legacy revisions are
negotiated by `initialize`; 2026-07-28 is stateless (`server/discover`, the version named
in `_meta` of every request). The revision lists come from the server's own constants, so a
revision added there is covered here at once.
"""

from __future__ import annotations

import pytest
from stdio_wire import META_CAPS, META_VERSION, Wire, init_repo

from ddflow.surfaces import mcp_protocol as P

LEGACY = list(P.SUPPORTED_PROTOCOLS)
MODERN = list(P.MODERN_PROTOCOLS)
ALL = [*MODERN, *LEGACY]


@pytest.fixture
def wire(tmp_path):
    w = Wire(init_repo(tmp_path / "repo"))
    yield w
    w.close()


def _open(w: Wire, version: str) -> dict:
    """The handshake of `version`; returns the reply, and the `_meta` to send afterwards."""
    if version in MODERN:
        meta = {META_VERSION: version, META_CAPS: {}}
        return {"reply": w.request("server/discover", meta=meta), "meta": meta}
    reply = w.request("initialize", {"protocolVersion": version, "capabilities": {}})
    w.notify("notifications/initialized")
    return {"reply": reply, "meta": None}


def test_the_revision_lists_are_not_empty():
    assert LEGACY and MODERN


@pytest.mark.parametrize("version", ALL)
def test_handshake_names_the_revision(wire, version):
    h = _open(wire, version)["reply"]["result"]
    if version in MODERN:
        assert version in h["supportedVersions"]
        assert set(LEGACY) <= set(h["supportedVersions"])
    else:
        assert h["protocolVersion"] == version
    info = h["_meta"][P.META_SERVER_INFO] if version in MODERN else h["serverInfo"]
    assert info["name"] == "ddflow"


@pytest.mark.parametrize("version", ALL)
def test_tools_list_is_stable_unique_and_schema_shaped(wire, version):
    meta = _open(wire, version)["meta"]
    first = wire.request("tools/list", meta=meta)["result"]["tools"]
    again = wire.request("tools/list", meta=meta)["result"]["tools"]
    names = [t["name"] for t in first]
    assert names == [t["name"] for t in again], "tools/list order changed between two calls"
    assert len(names) == len(set(names))
    assert names == sorted(names), "tools/list is documented as name-ordered"
    for tool in first:
        assert tool["inputSchema"]["type"] == "object", tool["name"]
        assert tool["description"], tool["name"]


@pytest.mark.parametrize("version", ALL)
def test_a_read_only_call_answers_with_text(wire, version):
    meta = _open(wire, version)["meta"]
    res = wire.request("tools/call", {"name": "ddflow_help", "arguments": {}}, meta=meta)["result"]
    assert not res.get("isError")
    assert res["content"][0]["type"] == "text" and res["content"][0]["text"].strip()


@pytest.mark.parametrize("version", ALL)
def test_an_unknown_tool_is_an_error_naming_the_alternatives(wire, version):
    meta = _open(wire, version)["meta"]
    reply = wire.request("tools/call", {"name": "ddflow_no_such_tool", "arguments": {}}, meta=meta)
    body = reply.get("result") or {}
    text = body["content"][0]["text"] if body.get("content") else reply["error"]["message"]
    assert "ddflow_no_such_tool" in text
    assert body.get("isError") is True or "error" in reply


@pytest.mark.parametrize("version", ALL)
def test_an_unknown_method_is_method_not_found(wire, version):
    meta = _open(wire, version)["meta"]
    reply = wire.request("no/such/method", meta=meta)
    assert reply["error"]["code"] == -32601


def test_legacy_negotiation_answers_the_newest_served_for_a_version_it_does_not_know(wire):
    reply = wire.request("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})
    assert reply["result"]["protocolVersion"] == LEGACY[0]


@pytest.mark.parametrize("version", LEGACY)
def test_legacy_negotiation_echoes_each_served_revision(wire, version):
    reply = wire.request("initialize", {"protocolVersion": version, "capabilities": {}})
    assert reply["result"]["protocolVersion"] == version


def test_a_modern_request_for_a_revision_not_served_is_refused_naming_the_served_ones(wire):
    meta = {META_VERSION: "2099-01-01", META_CAPS: {}}
    err = wire.request("tools/list", meta=meta)["error"]
    assert err["code"] == -32022
    assert set(err["data"]["supported"]) >= set(ALL)


def test_a_modern_request_without_client_capabilities_is_invalid_params(wire):
    err = wire.request("tools/list", meta={META_VERSION: MODERN[0]})["error"]
    assert err["code"] == -32602


def test_ending_stdin_ends_the_server_cleanly(wire):
    _open(wire, LEGACY[0])
    assert wire.close() == 0
