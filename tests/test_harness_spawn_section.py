"""P-spawn.descriptor: the descriptor's `[spawn]` section is typed, three-valued and strictly loaded.

Falsifier of the item: a descriptor with an unknown `[spawn]` key, or a three-valued key that is
not yes | no | unknown, loaded without complaint (the section was free strings). The shipped data
(P-spawn.facts) must stay valid and unchanged; unverified stays unverified.
"""

from __future__ import annotations

import re

import pytest

from ddflow.infra import paths
from ddflow.services import harnessreg, harnessv2
from ddflow.services.harnessv2 import DescriptorError
from ddflow.services.spawn import facts as F

CLAUDE_TEXT = (paths.package_dir() / "harnesses" / "claude.toml").read_text(encoding="utf-8")
OPENCODE_TEXT = (paths.package_dir() / "harnesses" / "opencode.toml").read_text(encoding="utf-8")


def _parse(text: str, name: str = "claude"):
    return harnessreg.parse(text, name)


def _with(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


def test_unknown_spawn_key_is_refused_naming_it():
    bad = _with(CLAUDE_TEXT, "[spawn]\n", '[spawn]\n"native.bogus" = "x"\n')
    with pytest.raises(DescriptorError, match=r"unknown key spawn\.native\.bogus"):
        _parse(bad)


def test_a_three_valued_key_outside_the_vocabulary_is_refused():
    bad = _with(CLAUDE_TEXT, '"native.blocking" = "no"', '"native.blocking" = "maybe"')
    with pytest.raises(DescriptorError, match=r"spawn\.native\.blocking must be one of"):
        _parse(bad)


@pytest.mark.parametrize("value", ["abc", "-1", "3.5", ""])
def test_depth_is_a_whole_number_unknown_or_none(value):
    bad = _with(CLAUDE_TEXT, '"native.depth" = "3"', f'"native.depth" = "{value}"')
    with pytest.raises(DescriptorError, match=r"spawn\.native\.depth"):
        _parse(bad)


def test_a_blank_text_value_is_refused():
    bad = _with(CLAUDE_TEXT, '"native.tool" = "Agent"', '"native.tool" = "  "')
    with pytest.raises(DescriptorError, match=r"spawn\.native\.tool is empty"):
        _parse(bad)


def test_a_non_string_value_is_refused():
    bad = _with(CLAUDE_TEXT, '"native.blocking" = "no"', '"native.blocking" = false')
    with pytest.raises(DescriptorError, match="expected str"):
        _parse(bad)


def test_launch_reference_needs_a_headless_argv():
    bad = _with(OPENCODE_TEXT, "[spawn]\n", '[spawn]\n"process.launch" = "headless"\n')
    stripped = harnessreg.parse(bad, "opencode") if harnessreg.get("opencode").headless else None
    assert stripped is not None  # opencode has a [headless]: the reference is valid
    no_headless = _with(CLAUDE_TEXT, "[spawn]\n", '[spawn]\n"process.launch" = "headless"\n')
    # drop the whole [headless] table and its fact records together, headers and bodies, so their
    # stray `value`/`source` lines do not orphan into a later table
    cut = re.sub(r"\[headless\]\n(?:[^\[\n][^\n]*\n)*", "", no_headless)
    cut = re.sub(r'\[facts\."headless\.[^\]]*\]\n(?:[^\[\n][^\n]*\n)*', "", cut)
    with pytest.raises(DescriptorError, match=r"spawn\.process\.launch = 'headless' needs a"):
        _parse(cut)


def test_the_typed_section_reads_the_shipped_facts_unchanged():
    sp = harnessreg.get("claude").spawn
    assert sp is not None and not sp.none
    assert sp.tri("native.blocking") == "no" and sp.tri("native.background") == "yes"
    assert sp.get("native.tool") == "Agent" and sp.get("native.depth") == "3"
    assert "--bg" in sp.route("process")["session"]
    assert harnessreg.get("kilo").spawn.tri("native.blocking") == "yes"


def test_a_key_left_out_is_not_verified_and_a_missing_section_is_none():
    assert harnessreg.get("kilo").spawn.get("native.model_param") is None
    assert harnessreg.get("kilo").spawn.tri("native.model_param") is None
    assert harnessreg.get("kilo").spawn.tri("native.depth") == "unknown"  # explicitly unknown
    assert harnessreg.get("aider").spawn is None


def test_none_true_documents_the_whole_section_absent():
    text = _with(CLAUDE_TEXT, "[spawn]\n", "[spawn]\nnone = true\n#")
    text = re.sub(r'^"(native|process)\.[^\n]*\n', "", text, flags=re.M)
    text = re.sub(r'\[facts\."spawn\.[^\]]*\]\n(?:[^\[\n][^\n]*\n)*', "", text)
    sp = _parse(text).spawn
    assert sp is not None and sp.none and sp.get("native.tool") is None


def test_every_shipped_value_is_overridable():
    over = harnessv2.parse_spawn_overrides(
        ["kilo.native.blocking=no", "kilo.native.depth=4", "kilo.manual.open=open a second shell"]
    )
    assert over == {
        "kilo": {
            "native.blocking": "no",
            "native.depth": "4",
            "manual.open": "open a second shell",
        }
    }
    got = F.load("kilo", ("kilo.native.blocking=no",))
    assert got is not None and got.spawn.tri("native.blocking") == "no"
    assert F.load("kilo").spawn.tri("native.blocking") == "yes"


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ("kilo.native.blocking=maybe", "must be one of"),
        ("kilo.native.bogus=x", "unknown key"),
        ("kilo", "expected harness.route.key=value"),
    ],
)
def test_an_invalid_override_is_refused(entry, why):
    with pytest.raises(DescriptorError, match=why):
        F.load("kilo", (entry,))


def test_a_descriptor_value_is_stripped_like_an_override():
    bad = _with(CLAUDE_TEXT, '"native.tool" = "Agent"', '"native.tool" = " Agent "')
    assert _parse(bad).spawn.get("native.tool") == "Agent"


def test_the_descriptor_tool_tops_up_the_table_native_call():
    got = F.load("claude")
    assert got.native.tool == "Agent" and got.native.arguments["isolation"] == "worktree"
    over = F.load("claude", ("claude.native.tool=Task",))
    assert over.native.tool == "Task" and over.native.arguments["isolation"] == "worktree"


def test_native_tool_none_documents_no_native_route():
    # native.tool = "none" documents the route as not provided: no native call, not even the
    # table's top-up (unlike a key left out or "unknown", which may fall back to the table).
    assert F.load("claude", ("claude.native.tool=none",)).native is None


def test_a_spawn_section_reads_for_a_harness_without_headless():
    # codex has a [spawn] section but no [headless]: its native call must still come from
    # [spawn], not be dropped because there is no process route.
    got = F.load("codex")
    assert got is not None and got.spawn.get("native.tool") == "spawn_agent"
    assert got.native is not None and got.native.tool == "spawn_agent"


def _claude_documented_absent() -> harnessreg.Harness:
    """claude with `[headless] none = true` and `[spawn] none = true`: nothing to launch, no native call."""
    text = _with(CLAUDE_TEXT, "[spawn]\n", "[spawn]\nnone = true\n#")
    text = re.sub(r'^"(native|process)\.[^\n]*\n', "", text, flags=re.M)
    text = re.sub(r'\[facts\."(spawn|headless)\.[^\]]*\]\n(?:[^\[\n][^\n]*\n)*', "", text)
    text = re.sub(
        r"^\[headless\]\n(?:[^\[\n][^\n]*\n)*", "[headless]\nnone = true\n\n", text, flags=re.M
    )
    return _parse(text)


def test_headless_and_spawn_both_none_stay_authoritative_over_the_table():
    # claude has a table entry (binary, argv, native call); a descriptor that documents both
    # routes absent must not fall back to it as if it had said nothing.
    got = F._from_descriptor(_claude_documented_absent())
    assert got is not None, "documented absence was handled as 'no descriptor facts'"
    assert got.argv == () and got.binary == "" and got.native is None
    assert got.spawn is not None and got.spawn.none


def test_an_override_supplied_native_tool_is_not_given_the_descriptor_provenance():
    got = F.load("claude", ("claude.native.tool=Custom",))
    assert got.native.tool == "Custom"
    assert got.native.status == "unverified"
    assert "override" in got.native.source
    # untouched: the descriptor's own tool keeps the provenance it recorded
    plain = F.load("claude")
    assert plain.native.tool == "Agent" and plain.native.status != "unverified"
