"""B-lane-mcp-timeout-under-load: a lane's ddflow MCP calls must survive a loaded host.

Two parts here (the third, the bounded-latency busy reply, is child task fix-B-lane-mcp-busy-bound),
descriptor-driven, none agent-specific:
1. the lane's private config sets a generous MCP tool timeout, by the key each harness descriptor
   names ([mcp].tool_timeout_key / tool_timeout_env / tool_timeout_unit);
2. the lane instructions tell the agent to fall back to the ddflow CLI and never to retry a
   mutating call blindly;
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters import toml as TOML
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR


class _Lazy:
    """`MT` resolved at first use, so on a tree without the module the tests FAIL (an assertion
    error naming the missing module) instead of failing at collection."""

    def __getattr__(self, name):
        import importlib

        return getattr(importlib.import_module("ddflow.services.lanes.mcp_timeout"), name)


MT = _Lazy()

# -- 1. the descriptor key and the lane config writers ---------------------------------------


def test_the_shipped_descriptors_name_the_timeout_key_or_say_unverified():
    claude, codex = HR.get("claude").mcp, HR.get("codex").mcp
    assert (claude.tool_timeout_env, claude.tool_timeout_unit) == ("MCP_TOOL_TIMEOUT", "ms")
    assert (codex.tool_timeout_key, codex.tool_timeout_unit) == ("tool_timeout_sec", "s")
    for h in ("kilo", "opencode"):
        m = HR.get(h).mcp
        assert (m.tool_timeout_key, m.tool_timeout_unit) == ("timeout", "ms")
        assert "UNVERIFIED" in m.tool_timeout_note  # listing vs call is not probed: said so


def test_the_opencode_family_server_entry_carries_the_generous_timeout():
    entry = OC.mcp_entry(Path("/r"), "lane-7")
    assert entry["timeout"] == 900_000  # ms, the descriptor's unit
    assert entry["environment"]["DDFLOW_AGENT"] == "lane-7"


def test_a_zero_timeout_or_an_unverified_descriptor_writes_nothing():
    m = HR.get("opencode").mcp
    assert "timeout" not in MT.with_timeout(replace(m, tool_timeout_s=0), {"command": "x"})
    bare = replace(m, tool_timeout_key="", tool_timeout_unit="", tool_timeout_s=0)
    assert MT.with_timeout(bare, {"command": "x"}) == {"command": "x"}
    assert MT.launch_env(bare) == {}


def test_a_descriptor_timeout_needs_a_unit_and_a_name(tmp_path):
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_timeout(replace(HR.get("codex").mcp, tool_timeout_unit=""), "t")
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_timeout(replace(HR.get("hermes").mcp, tool_timeout_s=5), "t")


def test_the_codex_home_config_gets_tool_timeout_sec(tmp_path):
    r = SimpleNamespace(repo=tmp_path, worktree=tmp_path, agent="lane-7")
    env = PR._home_config(r, HR.get("codex").mcp, tmp_path / "home")
    path = Path(env["CODEX_HOME"]) / "config.toml"
    doc = TOML.DEFAULT.loads(path.read_text("utf-8"))
    assert doc["mcp_servers"]["ddflow"]["tool_timeout_sec"] == 900


def test_the_claude_lane_gets_the_timeout_as_its_documented_variable():
    assert MT.launch_env(HR.get("claude").mcp) == {"MCP_TOOL_TIMEOUT": "900000"}
    assert MT.launch_env(HR.get("codex").mcp) == {}  # a key harness sets no variable


def test_the_mcp_flag_file_carries_the_timeout_key(tmp_path):
    import json

    r = SimpleNamespace(repo=tmp_path, worktree=tmp_path, agent="lane-7")
    f = PR._mcp_file(r, "opencode", tmp_path / "home", HR.get("opencode").mcp)
    assert json.loads(f.read_text())["mcp"]["ddflow"]["timeout"] == 900_000


# -- 2. the lane instructions ------------------------------------------------------------------


def test_the_lane_instructions_name_the_cli_fallback_and_forbid_a_blind_retry():
    text = OC.instructions("lane-7", "X-1", Path("/w"))
    assert "ddflow <verb> ... --agent lane-7" in text
    assert "times out" in text and "busy" in text
    assert "do not wait on it" in text and "first read the state" in text
    assert "never retry a mutating call blindly" in text.lower()


def test_a_reserved_variable_cannot_be_the_timeout_env():
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_timeout(replace(HR.get("claude").mcp, tool_timeout_env="PATH"), "t")


def test_a_value_without_a_destination_is_refused_and_zero_means_the_agents_default():
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_timeout(replace(HR.get("hermes").mcp, tool_timeout_s=5), "t")
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_timeout(replace(HR.get("codex").mcp, tool_timeout_s=-1), "t")
    HR._validate_tool_timeout(replace(HR.get("codex").mcp, tool_timeout_s=0), "t")  # legal


def test_a_project_override_reaches_the_opencode_family_entry():
    """The entry honours the project-effective [mcp] (a `.ddflow/harnesses.d` override), not only the
    shipped one: zero writes no key, a custom value is converted by the descriptor's unit."""
    m = HR.get("kilo").mcp
    off = OC.mcp_entry(Path("/r"), "lane-7", harness="kilo", mcp=replace(m, tool_timeout_s=0))
    assert "timeout" not in off
    custom = OC.mcp_entry(Path("/r"), "lane-7", harness="kilo", mcp=replace(m, tool_timeout_s=60))
    assert custom["timeout"] == 60_000
    assert OC._effective_mcp("kilo", SimpleNamespace(mcp=m)) is m
    env_form = replace(m, tool_timeout_key="", tool_timeout_env="KILO_MCP_TIMEOUT")
    assert MT.launch_env(env_form) == {"KILO_MCP_TIMEOUT": "900000"}


# -- Be8238800f6: the lane's tool calls must not wait on a prompt nobody answers ---------------


def test_the_codex_home_config_sets_the_server_approval_mode(tmp_path):
    r = SimpleNamespace(repo=tmp_path, worktree=tmp_path, agent="lane-7")
    env = PR._home_config(r, HR.get("codex").mcp, tmp_path / "home")
    doc = TOML.DEFAULT.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text("utf-8"))
    assert doc["mcp_servers"]["ddflow"]["default_tools_approval_mode"] == "approve"


def test_a_descriptor_without_an_approval_key_writes_none():
    m = HR.get("opencode").mcp
    assert (m.tool_approval_key, m.tool_approval_value) == ("", "")
    assert MT.with_approval(m, {"command": "x"}) == {"command": "x"}


def test_a_descriptor_approval_key_needs_a_value():
    m = HR.get("codex").mcp
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_approval(replace(m, tool_approval_value=""), "t")
    with pytest.raises(HR.DescriptorError):
        HR._validate_tool_approval(replace(m, tool_approval_key="", tool_approval_value="x"), "t")
