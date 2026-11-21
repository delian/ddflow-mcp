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


# -- the rare set is a knob (r-everything-configurable): `[mcp].rare_tools` ----------------


def _set(repo, body: str) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(body)


def test_the_default_rare_set_is_the_knob_default_and_names_the_measured_tail():
    """The frozen table is the knob's default, not a second copy that can drift; archdeps is in
    it (12 CLI calls and no MCP call in 1,335 transcripts, MTD-move-rare-tools-out-of-default)."""
    from ddflow.config import Config

    assert RARE_TOOLS == frozenset(Config().mcp.rare_tools)
    assert {"ddflow_archdeps", "ddflow_constellation", "ddflow_watch"} <= RARE_TOOLS
    assert {"ddflow_render", "ddflow_correct"} <= RARE_TOOLS
    assert {
        "ddflow_spawn",
        "ddflow_checkpoint",
        "ddflow_submodules",
        "ddflow_handoff",
    } <= RARE_TOOLS


def test_the_rare_set_is_settable_by_file_and_an_empty_one_lists_everything(repo, monkeypatch):
    _set(repo, "[mcp]\nrare_tools = []\n")
    assert _names(repo, monkeypatch, "all") == set(TOOLS)
    _set(repo, '[mcp]\nrare_tools = ["ddflow_wait", "show"]\n')  # a bare name is a tool name too
    got = _names(repo, monkeypatch, "all")
    assert got == set(TOOLS) - {"ddflow_wait", "ddflow_show"}


def test_the_rare_set_governs_the_family_union_too(repo, monkeypatch):
    """With the rare set empty, the view family lists a rare member's own optional arguments
    (perf's `cmd`); by default it does not. The member stays reachable either way."""
    monkeypatch.setenv("DDFLOW_MCP_TOOLS", "families")
    props = lambda: next(  # noqa: E731
        t for t in _rpc(Server(repo), "tools/list")["tools"] if t["name"] == "ddflow_view"
    )["inputSchema"]["properties"]
    assert "cmd" not in props()
    _set(repo, "[mcp]\nrare_tools = []\n")
    assert "cmd" in props()


def test_an_unknown_name_in_the_rare_set_is_tolerated_and_a_bad_one_refused(repo, monkeypatch):
    """A newer release's tool name in a shared config is ignored, never fatal; a value that is
    not a tool name at all is a config error naming the key."""
    from ddflow.config import Config

    _set(repo, '[mcp]\nrare_tools = ["ddflow_from_the_future"]\n')
    assert _names(repo, monkeypatch, "all") == set(TOOLS)
    _set(repo, '[mcp]\nrare_tools = ["not a name!"]\n')
    with pytest.raises(Exception, match="rare_tools"):
        Config.load(repo)


def test_a_family_call_passes_a_rare_tools_optional_argument_the_union_leaves_out():
    """The union leaves perf's `cmd` out of the view schema, but `ddflow_view action=perf cmd=...`
    still routes to the member with it (the contract: callable by family action, same arguments)."""
    assert "cmd" not in FS.family_entry("ddflow_view")["inputSchema"]["properties"]
    routed = FS.route("ddflow_view", {"action": "perf", "cmd": "true"})
    assert not isinstance(routed, str), routed
    assert (routed.tool, routed.args) == ("ddflow_perf", {"cmd": "true"})


def test_the_prose_copies_of_the_rare_set_name_every_default_tool():
    """The knob doc and the upgrade fragment spell the default list out by hand; they must not
    drift from `MCP_RARE_TOOLS` (the one runtime source)."""
    from pathlib import Path

    from ddflow.config_sections import mcp as section
    from ddflow.config_sections._docs import KNOB_DOCS

    root = Path(__file__).resolve().parent.parent
    frag = (root / "ddflow/templates/upgrade/unreleased/knob_added.mcp.rare_tools.toml").read_text()
    doc = KNOB_DOCS["mcp.rare_tools"]
    for name in section.MCP_RARE_TOOLS:
        assert f'"{name}"' in frag, name
    shorts = ", ".join(n.removeprefix("ddflow_") for n in section.MCP_RARE_TOOLS)
    assert shorts in doc, "the knob doc must spell the default list out, in order"


def test_a_next_hint_names_no_tool_the_flat_tier_leaves_out_by_the_configured_rare_set():
    """The next-step hints follow the same rare set as `tools/list`: with `ddflow_merge` made
    rare, the `all` tier does not list it, so no hint may point at it by name."""
    from ddflow.surfaces import mcp_next as N

    hint = {"tool": "ddflow_merge", "why": "x", "args_hint": {}}
    assert N._listed(hint, "all") == hint  # not rare by default
    assert N._listed(hint, "all", frozenset({"ddflow_merge"})) is None
    assert N._listed(hint, "full", frozenset({"ddflow_merge"})) == hint  # `full` lists it
