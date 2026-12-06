"""The guide's MCP route for `cleanup` names a family the default profile lists, or says it is not
listed and how to get it (B2db56099c4)."""

from __future__ import annotations

import re
from pathlib import Path

from ddflow.config import Config
from ddflow.surfaces.tools import families as F
from ddflow.surfaces.tools import profiles as PR

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide" / "parallelism.md"


def _cleanup_section() -> str:
    text = " ".join(GUIDE.read_text().split())
    start = text.index("**What `ddflow cleanup` reports and does.**")
    return text[start : text.index("| class |", start)]


def test_cleanup_is_served_by_the_family_the_guide_names():
    assert F.placement("ddflow_cleanup") == ("ddflow_doctor", "cleanup")


def test_guide_says_the_default_profile_does_not_list_the_cleanup_family():
    family, _ = F.placement("ddflow_cleanup")
    section = _cleanup_section()
    assert f"`{family}`" in section
    # Unconditional: a profile change must force the guide and this test to be updated.
    assert family not in PR.advertised_names(PR.DEFAULT_PROFILE)
    assert re.search(r"lean`? MCP profile[^.]*not list", section), section
    assert PR.DEFAULT_PROFILE == "lean"  # the name the guide documents
    # The remedy is valid TOML naming profiles that really list the family.
    for profile in ("families", "hot+families"):
        assert profile in PR.PROFILES and family in PR.advertised_names(profile)
        assert f'"{profile}"' in section
    assert hasattr(Config().mcp, "tools")  # the key the guide tells a user to set
    assert "`action=cleanup`" in section and "`apply=true`" in section
    assert 'tools = "families"' in section and "under `[mcp]`" in section
    assert "--item <id> --apply" in section
