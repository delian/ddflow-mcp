"""Bsetup-mcp-launch-uvx: `ddflow_setup` passes an empty launch and image, which were not read as the
default, so an install from git or a folder got `uvx ddflow-mcp`: another version, or none at all."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_adopt_launcher import GIT, installed  # noqa: F401  (a fixture)

from ddflow.services import adopt as A
from ddflow.surfaces import mcp


def _setup_over_mcp(repo: Path) -> dict:
    call = {"name": "ddflow_setup", "arguments": {"agents": "claude"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    reply = mcp.Server(repo, called_from=repo).handle(msg)
    assert not reply["result"].get("isError"), reply
    return json.loads((repo / ".mcp.json").read_text("utf-8"))["mcpServers"]["ddflow"]


def test_setup_over_mcp_registers_the_git_install_itself(repo: Path, installed):  # noqa: F811
    want = installed(GIT)
    assert want["command"].endswith("/bin/ddflow-mcp")
    assert _setup_over_mcp(repo)["command"] == want["command"]


@pytest.mark.parametrize("launch", ["", "auto"])
@pytest.mark.parametrize("direct_url", [GIT, None], ids=["git", "index"])
def test_an_empty_launch_is_auto(installed, launch: str, direct_url):  # noqa: F811
    assert installed(direct_url) == A._launch_entry(launch)


def test_an_empty_image_is_the_default_image():
    assert A._launch_entry("docker", "") == A._launch_entry("docker")
    assert A._launch_entry("docker", "")["args"][-1]


def test_running_setup_again_repairs_the_wrong_entry(repo: Path, installed):  # noqa: F811
    want = installed(GIT)
    wrong = {"mcpServers": {"ddflow": {"command": "uvx", "args": ["ddflow-mcp"]}}}
    (repo / ".mcp.json").write_text(json.dumps(wrong))
    assert _setup_over_mcp(repo)["command"] == want["command"]
