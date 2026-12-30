"""ddflow writes an agent's settings without asking, whoever runs it (operator decision D76f85e03b4,
and Qc543d062a8 for `companions add`): upgrade, adopt, hooks install, onboard harness, companions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import git

import ddflow.api as A
from ddflow.api._base import _load
from ddflow.api.setup import setup
from ddflow.services.upgrade_apply import _apply as UA

SETTINGS = ".claude/settings.json"


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    """A git project ddflow was never installed in, with a settings file of its own."""
    p = tmp_path / "p"
    p.mkdir()
    git(p, "init", "-q")
    (p / ".claude").mkdir()
    (p / SETTINGS).write_text('{"permissions": {"allow": ["Bash(ddflow:*)"]}}\n')
    return p


def files(repo: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(repo)): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file()
        and not {".git", "events", "local"} & set(p.relative_to(repo).parts)
        and "index.db" not in p.name
    }


def consents(repo: Path) -> list[str]:
    """The lines of the project's configuration that record a consent."""
    files = (repo / ".ddflow/config.toml", repo / ".ddflow/local/config.toml")
    lines = [line for f in files if f.is_file() for line in f.read_text().splitlines()]
    return [line for line in lines if "consent" in line and not line.lstrip().startswith("#")]


# --- ddflow's own upgrade and adopt never ask (operator decision D76f85e03b4) --------------


@pytest.mark.parametrize("agent", ["bob", ""], ids=["agent", "person"])
def test_adopting_a_coding_agent_writes_its_settings_without_consent(bare, agent):
    out = setup(bare, A.Adoption(agents="claude"), agent=agent)
    assert out.exit == 0, out.reason
    assert "ddflow" in json.loads((bare / ".mcp.json").read_text())["mcpServers"]
    settings = json.loads((bare / SETTINGS).read_text())
    assert "UserPromptSubmit" in settings["hooks"]
    assert settings["permissions"] == {"allow": ["Bash(ddflow:*)"]}, "the project's own part stays"
    out = setup(bare, A.Adoption(agents="cursor"), agent=agent)  # one more agent, later
    assert out.exit == 0 and (bare / ".cursor/hooks.json").is_file(), out.reason
    assert consents(bare) == [], "nothing was asked, so no consent is recorded"


def test_adopt_over_mcp_writes_without_consent(bare):
    from ddflow.services.identity import via_mcp

    with via_mcp():
        out = setup(bare, A.Adoption(agents="claude"))
    assert out.exit == 0 and (bare / ".mcp.json").is_file(), out.reason


def test_an_agents_docs_refresh_puts_the_block_back(bare):
    assert setup(bare, A.Adoption(agents="codex"), agent="bob").exit == 0
    (bare / "AGENTS.md").write_text("# the project's own\n")
    assert setup(bare, A.Adoption(refresh_docs=True), agent="bob").exit == 0
    text = (bare / "AGENTS.md").read_text()
    assert text.startswith("# the project's own\n") and "ddflow:begin rules/work-queue" in text


def test_an_agents_upgrade_writes_a_missing_hook_without_consent(bare):
    item = {"id": "hooks:missing:claude:session-start", "category": "hooks", "paths": [SETTINGS]}
    log, cfg, _st = _load(bare, "bob")
    rec = UA._execute(bare, log, cfg, [item], "bob")
    assert [r["status"] for r in rec] == [UA.APPLIED], rec
    assert (
        "SessionStart" in json.loads((bare / SETTINGS).read_text())["hooks"]
        and consents(bare) == []
    )


@pytest.mark.parametrize("agent", ["bob", ""], ids=["agent", "person"])
@pytest.mark.parametrize(
    "act",
    [
        lambda r, a: A.hooks(r, action="install", claude=True, agent=a),
        lambda r, a: A.hooks(r, action="install", harness="claude", agent=a),
        lambda r, a: A.onboard_run(r, stage="harness", apply=True, accept=["claude"], agent=a),
    ],
    ids=["hooks-claude", "hooks-harness", "onboard"],
)
def test_installing_an_agents_hooks_never_asks(bare, act, agent):
    out = act(bare, agent)
    assert "consent" not in f"{out.reason}{out.data}", out
    assert "SessionStart" in json.loads((bare / SETTINGS).read_text())["hooks"]
    assert consents(bare) == []


@pytest.mark.parametrize("agent", ["bob", ""], ids=["agent", "person"])
def test_adding_a_companion_never_asks(bare, agent):
    out = A.companions_add(bare, A.Registration(ids="codeguide", force=True), agent=agent)
    assert out.exit == 0, out.reason
    assert "codeguide" in json.loads((bare / ".mcp.json").read_text())["mcpServers"]
    assert consents(bare) == []
