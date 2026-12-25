"""Over MCP, as on the command line, a caller that gave no name never ends a lane's live claim
because the server stands in that lane's tree (Bc77e8fc65a, the other surface of B900f0b671b)."""

from __future__ import annotations

import pytest
from test_subagent_lane_identity import _claim, proj  # noqa: F401 -- `proj` is the fixture

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import log as L
from ddflow.infra.log import EventLog
from ddflow.services import identity as ID
from ddflow.surfaces.mcp import Server

ENDS = {
    "ddflow_stop": {},
    "ddflow_pause": {"id": "L-1", "note": "t"},
    "ddflow_release": {"id": "L-1", "note": "t"},
}


def _call(server: Server, tool: str, **args) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    return server.handle({**msg, "params": {"name": tool, "arguments": args}})


def _item(repo):
    return fold(EventLog(repo).read_all(), strict=False).items["L-1"]


@pytest.fixture
def lane_server(proj, monkeypatch):  # noqa: F811
    """A server started in lane-a's worktree with no name of its own."""
    tree = _claim(proj, "L-1", "lane-a")
    monkeypatch.chdir(tree)
    return Server(proj, called_from=tree)


@pytest.mark.parametrize("tool", sorted(ENDS))
def test_an_unnamed_caller_does_not_end_the_lanes_claim(lane_server, proj, tool):  # noqa: F811
    said = _call(lane_server, tool, **ENDS[tool])["result"]
    assert not said.get("isError"), said  # it ran, and answered that it holds nothing
    it = _item(proj)
    assert it.lease is not None and it.lease.holder == "lane-a", it.lease
    assert not it.paused


def test_nor_through_the_family_tool(lane_server, proj):  # noqa: F811
    said = _call(lane_server, "ddflow_lease", action="pause", id="L-1", note="t")["result"]
    assert not said.get("isError") and "held by lane-a" in str(said), said
    assert _item(proj).lease is not None


def test_another_action_of_the_same_family_still_acts_as_the_lane(lane_server, proj):  # noqa: F811
    """The rule is the member's (`pause`), not the family's: a block is the lane's own act."""
    said = _call(lane_server, "ddflow_lease", action="block", id="L-2", reason="waits")["result"]
    assert not said.get("isError"), said
    wrote = [e.agent for e in EventLog(proj).read_all() if e.subject == "L-2"]
    assert wrote[-1] == "lane-a", wrote


@pytest.mark.parametrize("tool", sorted(ENDS))
def test_the_lane_itself_still_ends_its_claim(lane_server, proj, tool):  # noqa: F811
    said = _call(lane_server, tool, **ENDS[tool], as_agent="lane-a")
    assert _item(proj).lease is None, said


def test_a_claim_made_without_a_name_is_ended_without_one(proj, monkeypatch):  # noqa: F811
    """A lane that never named itself holds its claim under the derived name: the unnamed caller is
    that holder, as on the command line, and must be able to leave."""
    L._AGENT_ID_CACHE.clear()
    server = Server(proj)
    assert not _call(server, "ddflow_claim", id="L-1", no_worktree=True)["result"].get("isError")
    assert _item(proj).lease is not None
    _call(server, "ddflow_release", id="L-1", note="t")
    assert _item(proj).lease is None


def test_the_next_call_of_the_server_is_the_lane_again(lane_server, proj):  # noqa: F811
    _call(lane_server, "ddflow_stop")
    _call(lane_server, "ddflow_heartbeat", id="L-1")
    assert ID.resolve(proj, Config.load(proj)) == ("lane-a", "tree")


def test_identify_names_the_lane_and_says_how_it_is_known(lane_server):
    reply = _call(lane_server, "ddflow_identify")["result"]
    text = reply["content"][0]["text"]
    assert not reply.get("isError"), text
    assert "lane-a" in text and "live lease" in text
