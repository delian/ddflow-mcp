"""A delegated caller on the default (lean) MCP profile can reach `cleanup` through an
already-listed family, and the guide names that route (B2db56099c4)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import rpc_call, tool_json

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


def test_item_scoped_apply_through_the_listed_family_disposes_the_finished_item(repo):
    from conftest import run_cli
    from test_tree_dispose import _released_tree

    from ddflow.infra.worktree import branch_exists
    from ddflow.surfaces.mcp import Server

    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == 0
    code, out, err = run_cli(tree, "abandon", "T1", "--reason", "fixture", agent="worker")
    assert code == 0, out + err
    family, action = F.placement("ddflow_cleanup")
    assert family in PR.advertised_names(PR.DEFAULT_PROFILE)
    body = tool_json(
        rpc_call(Server(repo, "sweeper"), family, action=action, item="T1", apply=True)
    )
    assert body["schema"] == "cleanup@1" and body["item"] == "T1"
    assert body["performed"], body  # applied, not a dry-run classification
    assert not tree.exists() and not branch_exists(repo, "ddflow/T1")


def test_guide_names_the_listed_route_and_not_the_unlisted_one():
    family, _ = F.placement("ddflow_cleanup")
    section = _cleanup_section()
    assert f"`{family}` action `cleanup`" in section
    assert "ddflow_doctor" not in section
