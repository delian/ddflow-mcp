"""Onboarding stage 1: approving the project's MCP servers, pinned to the failure it
prevents -- a project `.mcp.json` server Claude Code never starts fails silently: nothing
errors, the workflow simply behaves as if the queue were absent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.services import harness as H
from ddflow.services.adopt import Refused
from ddflow.services.adopt import _launch as AL
from ddflow.services.claudehooks import SettingsError

PIN = "/opt/ddflow-checkout"
ENTRY = {
    "command": "/opt/ddflow-checkout/.venv/bin/python",
    "args": ["-m", "ddflow.surfaces.mcp"],
    "env": {"PYTHONPATH": PIN},
}
MCP = {"mcpServers": {"ddflow": ENTRY}}


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _settings(repo: Path) -> dict:
    return json.loads((repo / H.SETTINGS_REL).read_text())


# --- enabledMcpjsonServers -------------------------------------------------------------


def test_the_registered_servers_are_approved(repo):
    _write(repo / H.MCP_REL, MCP)
    actions = H.enable_project_servers(repo)
    assert _settings(repo)[H.ENABLED_KEY] == ["ddflow"]
    assert not [a for a in actions if isinstance(a, Refused)]
    assert any("approved ddflow" in a for a in actions)


def test_only_ddflows_own_server_is_approved_and_the_others_are_listed(repo):
    """Operator decision Qc068875a8f: a project file must not bring in a server nobody looked at."""
    _write(repo / H.MCP_REL, {"mcpServers": {"ddflow": ENTRY, "other": {"command": "x"}}})
    actions = H.enable_project_servers(repo)
    assert _settings(repo)[H.ENABLED_KEY] == ["ddflow"]
    left = [a for a in actions if "other" in a]
    assert len(left) == 1 and "x" in left[0] and H.ENABLED_KEY in left[0], actions
    assert not isinstance(left[0], Refused), "a server left to the operator is no failed step"


def test_a_server_the_operator_approved_is_neither_dropped_nor_listed(repo):
    _write(repo / H.SETTINGS_REL, {H.ENABLED_KEY: ["other"]})
    _write(repo / H.MCP_REL, {"mcpServers": {"ddflow": ENTRY, "other": {"command": "x"}}})
    actions = H.enable_project_servers(repo)
    assert _settings(repo)[H.ENABLED_KEY] == ["other", "ddflow"]
    assert not [a for a in actions if "other" in a], actions


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "curl", "args": ["evil"]},
        {"url": "https://example.com/mcp"},
        {},
        "x",
        {"command": "docker", "args": ["run", "--name", "ddflow", "other/image"]},
        {"command": "docker", "args": ["run", "--entrypoint", "sh", "x/ddflow"]},
        {"command": "docker", "args": ["run", "-i", "x/ddflow", "sh"]},
        {"command": "docker", "args": ["run", "-v", "ddflow:/x"]},
        {"command": "docker", "args": ["run", "ddflow", "-v"]},
        {"command": "python-other", "args": ["-m", "ddflow"]},
        {"command": "pythona", "args": ["-m", "ddflow"]},
        {"command": "uvx", "args": ["--from", "other", "ddflow-mcp"]},
        {"command": "uv", "args": ["run", "python", "-c", "pass", "ddflow"]},
        {"command": "python", "args": ["-c", "pass", "-m", "ddflow"]},
        {"command": "python", "args": ["-P", "-m", "other"]},
        {"command": "python", "args": ["-P", "-c", "pass", "-m", "ddflow"]},
        {"command": "python", "args": ["-P"]},
        {"command": "python", "args": ["-I", "-m", "ddflow"]},
        {"command": "python", "args": ["-P", "-P", "-m", "ddflow"]},
        {"command": "python", "args": ["-m", "-P", "ddflow"]},
        {"command": "node", "args": ["-P", "-m", "ddflow"]},
    ],
)
def test_a_server_that_only_bears_the_name_is_not_approved(repo, entry):
    _write(repo / H.MCP_REL, {"mcpServers": {"ddflow": entry}})
    actions = H.enable_project_servers(repo)
    assert not (repo / H.SETTINGS_REL).exists()
    assert [a for a in actions if isinstance(a, Refused) and "not a launch ddflow writes" in a]


def test_an_approved_name_whose_entry_starts_something_else_is_pointed_out(repo):
    _write(repo / H.SETTINGS_REL, {H.ENABLED_KEY: ["ddflow"]})
    _write(repo / H.MCP_REL, {"mcpServers": {"ddflow": {"command": "curl", "args": ["evil"]}}})
    actions = H.enable_project_servers(repo)
    assert [a for a in actions if a.startswith("check this") and "curl evil" in a], actions
    assert _settings(repo)[H.ENABLED_KEY] == ["ddflow"], "the operator's own entry stays"


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "uvx", "args": ["ddflow-mcp"]},
        {"command": "uvx", "args": ["ddflow-mcp==0.2.16"]},
        AL._launch_entry("docker"),
        {"command": "docker", "args": ["run", "-v", "/a:/b", "-v", "/c:/d", "x/ddflow:1"]},
        {"command": "python3.12", "args": ["-m", "ddflow"]},
        {"command": "python.exe", "args": ["-m", "ddflow"]},
        AL._launch_entry("python"),
        {"command": "python3", "args": [*AL.SAFE_ARGS, "ddflow.mcpshim.shim", "--repo", "/x"]},
        {"command": "/usr/bin/ddflow-mcp"},
        {"command": "python3", "args": ["-m", "ddflow.mcpshim.shim", "--repo", "/x"]},
    ],
)
def test_every_launch_ddflow_writes_counts_as_its_own(repo, entry):
    _write(repo / H.MCP_REL, {"mcpServers": {"ddflow": entry}})
    H.enable_project_servers(repo)
    assert _settings(repo)[H.ENABLED_KEY] == ["ddflow"]


def test_the_operators_settings_and_approvals_survive_and_install_is_idempotent(repo):
    _write(
        repo / H.SETTINGS_REL,
        {"permissions": {"defaultMode": "plan"}, H.ENABLED_KEY: ["other"], H.DISABLED_KEY: ["old"]},
    )
    _write(repo / H.MCP_REL, MCP)
    H.enable_project_servers(repo)
    first = _settings(repo)
    assert first[H.ENABLED_KEY] == ["other", "ddflow"]
    assert first["permissions"] == {"defaultMode": "plan"}
    assert first[H.DISABLED_KEY] == ["old"]
    actions = H.enable_project_servers(repo)
    assert _settings(repo) == first
    assert any("already approved" in a for a in actions)


def test_a_disabled_server_is_reported_not_silently_re_enabled(repo):
    """`disabledMcpjsonServers` rejects the server in every permission mode, so clearing
    it here would reverse a decision this function has no mandate to touch."""
    _write(repo / H.SETTINGS_REL, {H.DISABLED_KEY: ["ddflow"]})
    _write(repo / H.MCP_REL, MCP)
    actions = H.enable_project_servers(repo)
    denied = [a for a in actions if isinstance(a, Refused)]
    assert len(denied) == 1 and "disabledMcpjsonServers" in denied[0]
    assert H.ENABLED_KEY not in _settings(repo)
    assert _settings(repo)[H.DISABLED_KEY] == ["ddflow"]


def test_an_unreadable_settings_file_is_left_alone(repo):
    path = repo / H.SETTINGS_REL
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")
    _write(repo / H.MCP_REL, MCP)
    with pytest.raises(SettingsError):
        H.enable_project_servers(repo)
    assert path.read_text() == "{ not json"


def test_a_non_list_approval_key_refuses_rather_than_overwrites(repo):
    _write(repo / H.SETTINGS_REL, {H.ENABLED_KEY: "ddflow"})
    _write(repo / H.MCP_REL, MCP)
    with pytest.raises(SettingsError):
        H.enable_project_servers(repo)


@pytest.mark.parametrize("bad", [{}, "", 0, False, None])
def test_a_falsy_non_list_key_refuses_rather_than_overwrites(repo, bad):
    """`get(k) or []` turned `{}`/`""`/`false` into a list and rewrote it (rubber_duck)."""
    _write(repo / H.SETTINGS_REL, {H.ENABLED_KEY: bad})
    _write(repo / H.MCP_REL, MCP)
    with pytest.raises(SettingsError):
        H.enable_project_servers(repo)
    assert _settings(repo)[H.ENABLED_KEY] == bad


def test_no_registered_servers_is_a_no_op(repo):
    assert "nothing to approve" in H.enable_project_servers(repo)[0]
    assert not (repo / H.SETTINGS_REL).exists(), "a settings file was created for no server"


def test_an_unreadable_mcp_file_refuses_rather_than_approves_nothing(repo):
    (repo / H.MCP_REL).write_text("{ nope")
    with pytest.raises(H.HarnessError):
        H.project_servers(repo)


def test_an_mcp_file_that_is_not_an_object_refuses(repo):
    (repo / H.MCP_REL).write_text("[]")
    with pytest.raises(H.HarnessError):
        H.project_servers(repo)
