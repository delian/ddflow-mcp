"""P-agent-parity.descriptor-data.cursor: the Cursor CLI's headless facts, documented, and why no lane starts.

Docs-only (no probe consent for cursor, D-any-to-any-answers-2026-11-26): `[headless]`, `[autonomy]`
and `[detect]` carry what cursor.com/docs/cli documents, each fact `documented` with its source and
date. The MCP door is NOT declared: the docs name ~/.cursor/mcp.json and CURSOR_CONFIG_DIR (which
moves cli-config.json) but never say the variable also moves mcp.json, so a lane door would be a
guess. `why_not` therefore keeps refusing the lane and names the missing door.
"""

from __future__ import annotations

import dataclasses

from ddflow.services import harnessreg as HR
from ddflow.services import lane_driver as LD
from ddflow.services.lanes import prepare as PR

CURSOR = HR.get("cursor")


def test_cursor_records_its_documented_headless_command():
    hl = CURSOR.headless
    assert hl.argv == ("agent", "-p")
    assert CURSOR.detect.client_names == ("Cursor",)
    assert hl.model_flag == "--model"
    assert (hl.output_flag, hl.output_format) == ("--output-format", "stream-json")
    assert hl.resume_flag == "--resume"
    assert hl.dir_flag == "--workspace"
    assert hl.lane_argv == ("--trust", "--approve-mcps")
    assert CURSOR.autonomy.profiles[hl.autonomy] == "--force"


def test_no_lane_starts_without_a_verified_mcp_door():
    m = CURSOR.mcp
    assert not m.config_file and not CURSOR.headless.mcp_flag
    why = PR.why_not("cursor")
    assert "mcp_flag" in why and "config_file" in why
    assert "CURSOR_CONFIG_DIR does NOT move mcp.json" in m.note  # verified by the probe
    assert "XA-lane-home-dir-door" in m.note and "CURSOR_API_KEY" in m.note


def test_the_launch_spec_renders_the_documented_flags():
    spec = LD.spec_from_headless(
        "c", CURSOR.headless, autonomy=CURSOR.autonomy, model="m", session="s", cwd="/w"
    )
    a = list(spec.argv)
    assert a[:4] == ["agent", "-p", "--trust", "--approve-mcps"]
    assert a[a.index("--workspace") + 1] == "{dir}" and a[a.index("--resume") + 1] == "{session}"
    assert "--force" in a and a[-2:] == ["--output-format", "stream-json"]


def test_every_headless_autonomy_and_detect_fact_is_sourced_and_dated():
    sections = ("headless", "autonomy", "detect")
    given = [
        f"{sec}.{f.name}"
        for sec in sections
        for f in dataclasses.fields(getattr(CURSOR, sec))
        if f.name != "none" and getattr(getattr(CURSOR, sec), f.name)
    ]
    values = sorted({*given, *(k for k in CURSOR.facts if k.split(".")[0] in sections)})
    assert "headless.argv" in values and "autonomy.profiles" in values
    for k in values:
        fact = CURSOR.facts.get(k)
        assert fact is not None, f"{k} has a value but no [facts] entry"
        assert fact["s"] in ("verified", "documented", "unverified"), k
        assert fact["d"] == "2026-11-27" and fact["src"], k
        if fact["s"] == "verified":
            assert fact.get("ver") == "2026.11.22-e9042b2", k  # the probed CLI
