"""Keep the MCP help's default profile claim tied to the served ``tools/list``."""

from __future__ import annotations

import re

import pytest

from ddflow.services import help as H
from ddflow.surfaces.mcp import Server
from ddflow.surfaces.tools import profiles as P

_DEFAULT_PROFILE_COUNT = re.compile(r"default `lean` profile lists (\d+) tools")


def _default_listing(repo, monkeypatch):
    # The real default resolution ([mcp].tools default -> settle), not a forced profile:
    # a change to the knob default or to settle() must fail here, not pass silently.
    monkeypatch.delenv("DDFLOW_MCP_TOOLS", raising=False)
    server = Server(repo)
    assert server.tier == P.DEFAULT_PROFILE
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]


def _assert_help_count_matches(listing):
    claimed = _DEFAULT_PROFILE_COUNT.search(H.render_topic("mcp"))
    assert claimed is not None, "help must state the default lean profile's tool count"
    assert int(claimed.group(1)) == len(listing), (
        f"help claims {claimed.group(1)} tools, tools/list has {len(listing)}"
    )


def test_ba13658e33f_help_count_matches_default_tools_list(repo, monkeypatch):
    """The narrative count must change with the default profile, not drift from it."""
    _assert_help_count_matches(_default_listing(repo, monkeypatch))


def test_ba13658e33f_count_check_tracks_stubbed_help_and_listing_counts(monkeypatch):
    """Matching non-current counts pass; a one-tool mismatch is still caught."""
    stub_count = 7
    listing = [{"name": f"stub-{n}"} for n in range(stub_count)]
    monkeypatch.setattr(
        H,
        "render_topic",
        lambda _topic: f"default `lean` profile lists {stub_count} tools",
    )
    _assert_help_count_matches(listing)
    with pytest.raises(AssertionError, match=r"help claims \d+ tools, tools/list has \d+"):
        _assert_help_count_matches(listing[:-1])
