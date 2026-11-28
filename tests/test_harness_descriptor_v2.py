"""Descriptor v2: strict, three-valued, backward compatible."""

from __future__ import annotations

import pytest

from ddflow.services import harnessreg
from ddflow.services.harnessreg import DescriptorError, parse

BASE = """
id = "acme"
rank = 1
family = "acme"
delta = "acme.md"
[mcp]
path = ".acme/mcp.json"
shape = "mcpServers"
[verified]
date = "2026-10-29"
sources = ["https://example.com"]
"""


def p(extra: str = ""):
    return parse(BASE + extra, "acme")


#: Shipped descriptors that declare v2 sections, read from their vendor's docs. Every other one
#: still loads with them absent, which means not verified. A new one fails below, so it is noticed.
V2_DECLARED = {
    "grok",
    "vibe",
    "claude",
    "kilo",
    "opencode",
    "hermes",
    "codex",
    "gemini",
    "copilot",
    "cursor",
    "qwen",
}

#: Shipped descriptors that fill the reserved [acp] section (XA-headless-facts-claude-kilo).
ACP_DECLARED = {"claude", "kilo", "hermes"}


def test_shipped_descriptors_still_load_with_v2_not_verified():
    shipped = harnessreg.load()
    assert shipped
    declared = {h.id for h in shipped if h.detect or h.headless or h.autonomy}
    assert declared == V2_DECLARED, (sorted(declared - V2_DECLARED), sorted(V2_DECLARED - declared))
    for h in shipped:
        if h.id not in V2_DECLARED:
            assert h.detect is None and h.headless is None and h.autonomy is None
        filled = set(h.reserved) - {"spawn"}  # [spawn] is filled by P-spawn.facts (its own test)
        if h.id not in ACP_DECLARED:  # [acp] is the one other reserved section a shipped one fills
            assert filled == set()


def test_a_shipped_v2_section_keeps_its_values_and_its_source():
    grok = next(h for h in harnessreg.load() if h.id == "grok")
    assert grok.detect.process_names == ("grok",)
    assert grok.headless.argv == ("grok", "-p") and grok.headless.autonomy == "always-approve"
    assert grok.autonomy.profiles == {"always-approve": "--always-approve"}
    for key in ("detect.process_names", "headless.argv", "autonomy.profiles"):
        fact = grok.facts[key]
        assert fact["s"] == "documented" and fact["src"].startswith("https://docs.x.ai/build/")


def test_all_v2_sections_parse():
    h = p(
        """
[detect]
client_names = ["acme-cli"]
env = ["ACME_SESSION"]
[headless]
argv = ["acme", "-p"]
model_flag = "--model"
autonomy = "yolo"
exit_codes = { "1" = "error" }
[autonomy]
profiles = { yolo = "--yes" }
files = { ".acme/p.json" = "permissions" }
[continuation]
mechanism = "stop-hook-block"
cap = 5
[meters]
context = "statusline"
[caps]
mcp_tools = 128
[telemetry]
transcript_path = "~/.acme/t.jsonl"
[spawn]
none = true
[test]
argv = "acme -p hi"
"""
    )
    assert h.detect.client_names == ("acme-cli",)
    assert h.headless.exit_codes == {"1": "error"} and h.caps.mcp_tools == 128
    assert h.continuation.mechanism == "stop-hook-block" and h.headless.autonomy == "yolo"
    assert h.headless.argv == ("acme", "-p") and h.headless.model_flag == "--model"
    assert h.autonomy.files == {".acme/p.json": "permissions"}
    assert h.meters.context == "statusline"
    assert h.telemetry.transcript_path == "~/.acme/t.jsonl"
    assert h.autonomy.profiles == {"yolo": "--yes"} and h.detect.env == ("ACME_SESSION",)
    assert h.continuation.cap == 5 and h.reserved["spawn"].none
    assert h.reserved["test"].values == {"argv": "acme -p hi"}


def test_falsy_value_is_still_a_fact():
    assert p("[caps]\nsubagent_depth = 0\n").caps.subagent_depth == 0


def test_none_is_documented_absence_and_absent_is_not_verified():
    h = p("[continuation]\nnone = true\n")
    assert h.continuation.none is True and h.caps is None


@pytest.mark.parametrize(
    "extra, needle",
    [
        ("[caps]\nmcp_tool = 3\n", r"unknown key\(s\) mcp_tool"),
        ("[caps]\nmcp_tools = '3'\n", "expected int"),
        ("[caps]\nmcp_tools = -1\n", "negative"),
        ("[caps]\n", "empty"),
        ("[caps]\nnone = true\nsubagent_depth = 0\n", "none = true and also"),
        ("[continuation]\nmechanism = 'none'\ncap = 10\n", "need a mechanism"),
        ("[continuation]\ncap = 0\n", "need a mechanism"),
        ("[continuation]\nmechanism = ''\n", "continuation.mechanism"),
        ("[detect]\nnone = false\n", "gives no values"),
        ("[continuation]\nmechanism = ''\ncap = 3\n", "continuation.mechanism"),
        ("[caps]\nnone = true\nmcp_tools = 3\n", "none = true and also"),
        ("[continuation]\nmechanism = 'magic'\n", "continuation.mechanism"),
        ("[continuation]\ncap = 3\n", "need a mechanism"),
        ("[headless]\nautonomy = 'yolo'\n", "headless.autonomy"),
        ("[headless]\nautonomy = ''\n", "headless.autonomy"),
        ("[spawn]\n", "exactly one"),
        ("[spawn]\nnone = true\nx = 'y'\n", "exactly one"),
        ("[bot]\nn = 3\n", r"bot\]\.n"),
        ("[nonsense]\nx = 1\n", "unknown top-level"),
    ],
)
def test_strict_errors_name_the_key(extra, needle):
    with pytest.raises(DescriptorError, match=needle):
        p(extra)


def test_validate_rejects_built_record_with_none_mechanism():
    from ddflow.services import harnessv2

    with pytest.raises(DescriptorError, match="need a mechanism"):
        harnessv2.validate(
            {"continuation": harnessv2.Continuation(mechanism="none", cap=10)}, "x.toml"
        )
