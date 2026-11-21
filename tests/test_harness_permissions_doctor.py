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


def test_a_descriptor_without_autonomy_is_not_a_finding(repo):
    assert _doctor(repo, "") == []


def test_launch_flags_are_clean(repo):
    assert _doctor(repo, '[autonomy]\nprofiles = { yolo = "--yes" }\n') == []


def test_an_unreadable_allowlist_is_a_finding(repo):
    (repo / ".acmex").mkdir()
    (repo / ".acmex/s.json").write_text("{not json")
    found = _doctor(repo, '[autonomy]\nfiles = { ".acmex/s.json" = "json:permissions.allow" }\n')
    assert len(found) == 1 and "left alone" in found[0]["what"]


def test_not_verified_is_listed_apart_never_as_fine(repo):
    (repo / LOCAL).mkdir(parents=True, exist_ok=True)
    (repo / LOCAL / "acmex.toml").write_text(DESC, encoding="utf-8")
    out = harness_view(repo, what="doctor", id="acmex")
    assert "acmex" in out.data["permissions_unverified"]
    assert "NOT VERIFIED" in out.data["message"] or out.data["findings"]


def test_a_failing_doctor_still_names_the_not_verified_agents(repo, monkeypatch):
    (repo / LOCAL).mkdir(parents=True, exist_ok=True)
    (repo / LOCAL / "acmex.toml").write_text(DESC + "[autonomy]\nnone = true\n", encoding="utf-8")
    other = DESC.replace("acmex", "acmey").replace("rank = 99", "rank = 98")
    (repo / LOCAL / "acmey.toml").write_text(other, encoding="utf-8")
    monkeypatch.setattr("ddflow.api.harness.AD.adopted_agents", lambda _repo: ["acmex", "acmey"])
    out = harness_view(repo, what="doctor")
    assert out.exit != 0 and out.data["permissions_unverified"] == ["acmey"]
    assert "NOT VERIFIED for: acmey" in out.data["message"]
