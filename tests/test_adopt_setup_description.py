"""Badopt-setup-desc-understates: ddflow_setup said it "registers nothing else" while it wrote configs,
hooks, commands, skills and rules for every agent, so an agent asked for consent to far less."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.surfaces import mcp

ROOT = Path(__file__).resolve().parents[1]

#: The words that own up to a file, and a file setup writes for claude or cursor.
SAID = {
    ".ddflow/": ".ddflow/config.toml",
    "driver docs": "docs/ddflow/drivers/implement-phase.md",
    "a block in AGENTS.md": "AGENTS.md",
    "git hooks": ".git/hooks/pre-commit",
    "MCP entry": ".mcp.json",
    "hooks": ".claude/settings.json",
    "commands": ".claude/commands/implement.md",
    "subagents": ".claude/agents/ddflow-reviewer.md",
    "skills": ".claude/skills/ddflow-delegate/SKILL.md",
    "rules": ".cursor/rules/ddflow.mdc",
}


def _tool() -> dict:
    return mcp.TOOLS["ddflow_setup"]


def test_the_description_names_every_kind_of_file_setup_writes(repo: Path):
    call = {"name": "ddflow_setup", "arguments": {"agents": "claude,cursor"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    assert not mcp.Server(repo, called_from=repo).handle(msg)["result"].get("isError")
    for words, path in SAID.items():
        assert (repo / path).is_file(), path
        assert words in _tool()["description"], f"{path} is written and not said"


def test_it_says_that_the_default_is_every_agent_and_to_ask_first():
    text = _tool()["description"]
    assert "nothing else" not in text
    assert "(default: ALL)" in text and "Ask the operator which agents first" in text
    agents = mcp._schema(_tool())["properties"]["agents"]["description"]
    assert agents.startswith("Comma-separated agents to set up: claude,")


@pytest.mark.parametrize(
    "words", ["git hooks", "MCP", "commands", "subagents", "skills", "rules", "every agent"]
)
def test_the_guide_says_it_too(words: str):
    guide = (ROOT / "docs/guide/adoption.md").read_text("utf-8")
    row = next(x for x in guide.splitlines() if x.startswith("| `ddflow_setup` |"))
    assert words in row
