"""The MCP initialize handshake does no work its charter does not render (Bdd0dbf56e8).

On a project with ~50 worktrees and a long event log, the live instructions build ran the
whole recovery scan (a git process per tree), the plan and the loop detector to fill counts
the shipped charter never prints: initialize answered after 56-78 s, past the client's 30 s
connect timeout, and the server never connected. The counts are computed only for a project
template that renders them, and the recovery scan is then the bounded read-only view.
"""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.api import surf_mcp
from ddflow.services import leases as L
from ddflow.surfaces.mcp import _instructions


@pytest.fixture
def adopted(repo):
    run_cli(repo, "init")
    return repo


def _spy(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(L, "scan", lambda *a, **k: calls.append(f"scan view={k.get('view')}") or [])
    monkeypatch.setattr(surf_mcp.PR, "detect", lambda *a, **k: calls.append("detect") or [])
    real_plan = surf_mcp.plan_for

    def plan(*a, **k):
        calls.append("plan")
        return real_plan(*a, **k)

    monkeypatch.setattr(surf_mcp, "plan_for", plan)
    return calls


def test_the_shipped_charter_handshake_runs_no_queue_scan(adopted, monkeypatch):
    calls = _spy(monkeypatch)
    _instructions(adopted)
    assert calls == []


def test_a_project_template_that_renders_the_counts_gets_a_bounded_scan(adopted, monkeypatch):
    tpl = adopted / "mine.md"
    tpl.write_text("{{ recoverable }} {{ loops }} {{ ready }}\n", encoding="utf-8")
    prompts = adopted / ".ddflow" / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "mcp_instructions.md").write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
    calls = _spy(monkeypatch)
    _instructions(adopted)
    assert "plan" in calls and "detect" in calls  # canary: the spies are on the real path
    assert "scan view=True" in calls
    assert "scan view=None" not in calls and "scan view=False" not in calls


def _initialize(repo):
    from ddflow.surfaces.mcp import Server

    return Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {}},
        }
    )


def test_the_initialize_request_itself_runs_no_queue_scan(adopted, monkeypatch):
    calls = _spy(monkeypatch)
    assert "instructions" in _initialize(adopted)["result"]
    assert calls == []


def test_the_initialize_request_reaches_the_spies_for_a_counting_template(adopted, monkeypatch):
    """The canary of the test above: the same request, a template that renders the counts,
    must fire the spies -- so `calls == []` there is a measurement, not a dead patch."""
    prompts = adopted / ".ddflow" / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "mcp_instructions.md").write_text(
        "{{ recoverable }} {{ loops }}\n", encoding="utf-8"
    )
    calls = _spy(monkeypatch)
    _initialize(adopted)
    assert "scan view=True" in calls and "detect" in calls
