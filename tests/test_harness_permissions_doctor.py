"""`ddflow harness doctor` names an agent whose declared unattended profile still stalls."""

from __future__ import annotations

from pathlib import Path

from ddflow.api import harness_view

LOCAL = Path(".ddflow") / "harnesses.d"
DESC = """id = "acmex"
rank = 99
family = "claude-code"
delta = "acmex.md"
[mcp]
path = ".acmex.json"
shape = "mcpServers"
[verified]
date = "2026-11-11"
sources = ["https://example.com"]
"""


def _doctor(repo, extra: str):
    (repo / LOCAL).mkdir(parents=True, exist_ok=True)
    (repo / LOCAL / "acmex.toml").write_text(DESC + extra, encoding="utf-8")
    out = harness_view(repo, what="doctor", id="acmex")
    return [f for f in out.data["findings"] if f["area"] == "permissions"]


def test_an_incomplete_allowlist_is_a_finding(repo):
    found = _doctor(repo, '[autonomy]\nfiles = { ".acmex/s.json" = "json:permissions.allow" }\n')
    assert len(found) == 1 and "prompt for every tool call" in found[0]["what"]


def test_a_documented_absence_is_a_finding(repo):
    assert len(_doctor(repo, "[autonomy]\nnone = true\n")) == 1


def test_not_verified_is_not_a_finding(repo):
    assert _doctor(repo, "") == []


def test_launch_flags_are_clean(repo):
    assert _doctor(repo, '[autonomy]\nprofiles = { yolo = "--yes" }\n') == []
