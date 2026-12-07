"""A delegated caller on the default (lean) MCP profile can reach `cleanup` through an
already-listed family, and the guide names that route (B2db56099c4)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git, rpc_call, tool_json

from ddflow.surfaces.tools import families as F
from ddflow.surfaces.tools import profiles as PR

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide" / "parallelism.md"


def _cleanup_section() -> str:
    text = " ".join(GUIDE.read_text().split())
    start = text.index("**What `ddflow cleanup` reports and does.**")
    return text[start : text.index("| class |", start)]


def test_cleanup_is_served_by_a_family_the_lean_profile_lists():
    family, action = F.placement("ddflow_cleanup")
    assert action == "cleanup"
    assert family in PR.advertised_names(PR.DEFAULT_PROFILE), family


def test_the_family_call_on_the_lean_profile_reports_cleanup(repo):
    from ddflow.surfaces.mcp import Server

    family, action = F.placement("ddflow_cleanup")
    body = tool_json(rpc_call(Server(repo, "sweeper"), family, action=action))
    assert body.get("schema") == "cleanup@1" or "trees" in body or "Nothing to clean" in str(body)


def test_guide_names_the_listed_route_and_not_the_unlisted_one():
    family, _ = F.placement("ddflow_cleanup")
    section = _cleanup_section()
    assert f"`{family}` action `cleanup`" in section
    assert "ddflow_doctor" not in section
