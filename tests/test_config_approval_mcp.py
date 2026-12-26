"""A guarded config write over MCP takes the operator's approval, as on the command line.

`ddflow_configure` has had the route since fix-B949092ce11, untested, while the guide went on saying
that it takes no approval id. A review quoted the guide and a bug was filed for a gap that was not
there (Bb003f42f54).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from test_approvals_mcp import person_approves

from ddflow.config import Config
from ddflow.services import configwrite as CW
from ddflow.surfaces.mcp import Server

AGENT = "lane-a"
GUIDE = Path(__file__).resolve().parents[1] / "docs" / "guide" / "security.md"


def _configure(repo, agent=AGENT, **arguments):
    call = {"name": "ddflow_configure", "arguments": {**arguments, "as_agent": agent}}
    reply = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    return reply["result"]["content"][0]["text"]


def _written(repo):
    """What the two files themselves say of `health.mode`: (committed, this machine's)."""
    said = []
    for path in (".ddflow/config.toml", ".ddflow/local/config.toml"):
        text = (repo / path).read_text(encoding="utf-8") if (repo / path).exists() else ""
        said.append(tomllib.loads(text).get("health", {}).get("mode"))
    return tuple(said)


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
    assert _written(repo) == (None, None)
    _configure(repo, **edit, approval=asked[1])
    assert mode() == "apply" and _written(repo) == (None, "apply")
    # spent: the very same change is not made a second time
    done = CW.apply_edit(repo, CW.SetPairs([("health.mode", "off")]), layer="local", person=True)
    assert not done.error and mode() == "off"
    _configure(repo, **edit, approval=asked[1])
    assert _written(repo) == (None, "off")


def test_an_unspent_approval_is_for_the_change_it_was_asked_for(repo):
    assert run_cli(repo, "init")[0] == 0
    asked = {"set": "health.mode", "value": "apply", "local": True}
    found = re.search(
        r"approval (Q[0-9a-f]+) requested", _configure(repo, **asked, approval="request")
    )
    assert found and person_approves(repo, found[1])[0] == 0
    for other in ({"value": "off"}, {"set": "dispatch.mode", "value": "launch"}, {"local": False}):
        _configure(repo, **{**asked, **other}, approval=found[1])
        now = Config.load(repo, env={})
        assert (now.health.mode, now.dispatch.mode) == ("propose", "propose"), other
        assert _written(repo) == (None, None), other
    _configure(repo, **asked, approval=found[1])  # still good for its own
    assert _written(repo) == (None, "apply")


def test_the_guide_names_the_route_on_both_surfaces():
    text = GUIDE.read_text(encoding="utf-8")
    assert "takes no approval id" not in text
    assert "ddflow config KEY VALUE --approval request" in text and 'approval="request"' in text
