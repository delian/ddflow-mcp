"""A guarded config write over MCP takes the operator's approval, as on the command line.

`ddflow_configure` has had the route since fix-B949092ce11, untested, while the guide went on saying
that it takes no approval id. A review quoted the guide and a bug was filed for a gap that was not
there (Bb003f42f54).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import run_cli
from test_approvals_mcp import person_approves

from ddflow.config import Config
from ddflow.surfaces.mcp import Server

AGENT = "lane-a"
GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide" / "security.md"


def _configure(repo, agent=AGENT, **arguments):
    call = {"name": "ddflow_configure", "arguments": {**arguments, "as_agent": agent}}
    reply = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    return reply["result"]["content"][0]["text"]


@pytest.mark.parametrize(
    "edit",
    [{"set": "health.mode", "value": "apply"}, {"toml": '[health]\nmode = "apply"\n'}],
    ids=["set", "toml"],
)
def test_the_whole_route_works_over_mcp(repo, edit):
    assert run_cli(repo, "init")[0] == 0
    edit = {**edit, "local": True}

    def mode():
        return Config.load(repo, env={}).health.mode

    assert "health.mode" in _configure(repo, **edit) and mode() == "propose"
    asked = re.search(
        r"approval (Q[0-9a-f]+) requested", _configure(repo, **edit, approval="request")
    )
    assert asked and mode() == "propose"
    assert "pending" in _configure(repo, **edit, approval=asked[1]) and mode() == "propose"
    assert person_approves(repo, asked[1])[0] == 0
    assert "lane-a" in _configure(repo, agent="lane-b", **edit, approval=asked[1])  # not theirs
    assert mode() == "propose"
    _configure(repo, **edit, approval=asked[1])
    assert mode() == "apply"
    off = {"set": "health.mode", "value": "off", "local": True}
    _configure(repo, **off, approval=asked[1])  # spent, and for another value
    assert mode() == "apply"


def test_the_guide_names_the_route_on_both_surfaces():
    text = GUIDE.read_text(encoding="utf-8")
    assert "takes no approval id" not in text
    assert "ddflow config KEY VALUE --approval request" in text and 'approval="request"' in text
