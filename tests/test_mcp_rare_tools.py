"""The rarely used tools are out of the always-on lists, never out of reach
(MTD-move-rare-tools-out-of-default): not advertised by the flat `all` tier, their optional
arguments not listed by their family, yet every one callable by its own name and by its family
action, and listed flat by `[mcp].tools = full`."""

from __future__ import annotations

import json

import pytest

from ddflow.surfaces.mcp import TOOLS, Server
from ddflow.surfaces.tools import families as F
from ddflow.surfaces.tools import family_schema as FS
from ddflow.surfaces.tools.rare import RARE_TOOLS


def _rpc(srv: Server, method: str, params: dict | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return srv.handle(msg)["result"]


def _names(repo, monkeypatch, tier: str) -> set[str]:
    monkeypatch.setenv("DDFLOW_MCP_TOOLS", tier)
    return {t["name"] for t in _rpc(Server(repo), "tools/list")["tools"]}


def test_every_rare_tool_is_a_real_tool_in_a_family():
    assert RARE_TOOLS <= set(TOOLS)
    assert all(F.placement(t).family in F.FAMILIES for t in RARE_TOOLS)


def test_all_leaves_the_rare_tools_out_and_full_lists_every_tool(repo, monkeypatch):
    assert _names(repo, monkeypatch, "all") == set(TOOLS) - RARE_TOOLS
    assert _names(repo, monkeypatch, "full") == set(TOOLS)


@pytest.mark.parametrize("tool", sorted(RARE_TOOLS))
def test_a_rare_tool_stays_callable_by_name_and_by_family_action(repo, monkeypatch, tool):
    """Routed, not run: a call that reaches the member has been resolved to it and checked."""
    monkeypatch.setenv("DDFLOW_MCP_TOOLS", "all")
    assert tool not in _names(repo, monkeypatch, "all")
    place = F.placement(tool)
    routed = FS.route(place.family, {"action": place.action})
    assert not isinstance(routed, str) or "unknown action" not in routed, routed
    if not isinstance(routed, str):
        assert routed.tool == tool
    assert place.action in F.FAMILIES[place.family].actions()
    reply = _rpc(Server(repo), "tools/call", {"name": tool, "arguments": {"_probe": 1}})
    text = " ".join(c["text"] for c in reply["content"])
    assert "unknown tool" not in text.lower(), text


def test_the_family_listing_leaves_out_a_rare_tools_optional_arguments_only():
    for tool in RARE_TOOLS:
        for arg, (_k, _d, req) in FS.member_props(tool).items():
            if arg == FS.ACTION:
                continue
            assert FS.unlisted_arg(tool, arg, req) == (not req)
    assert not FS.unlisted_arg("ddflow_gate_record", "evidence", False)
    entry = json.dumps(FS.family_entry("ddflow_doctor"))
    assert "hooks" in entry  # the action is still in the enum and the description
