"""Who ddflow asks before it writes a file it shares with other tools.

Its own `upgrade` and `adopt` ask nobody (operator decision D76f85e03b4). `hooks install`, `onboard
harness` and `companions add` ask before the FIRST write (Q4e44982571): a person's own run is the
consent and is recorded, an agent needs the operator's approval, a file that already holds ddflow's
entries was consented to."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from helpers import git

import ddflow.api as A
from ddflow.api._base import _load
from ddflow.api.setup import setup
from ddflow.config import Config
from ddflow.services import file_consent as FC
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


def consents(repo: Path) -> dict[str, bool]:
    return dict(Config.load(repo).adapters.managed_files_consent)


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
    assert consents(bare) == {}, "nothing was asked, so no consent is recorded"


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
    assert FC.holds_ours(bare / SETTINGS) and consents(bare) == {}


# --- an agent is refused before anything is written ------------------------------------


@pytest.mark.parametrize(
    "act",
    [
        lambda r: A.hooks(r, action="install", claude=True, agent="bob"),
        lambda r: A.hooks(r, action="install", harness="claude", agent="bob"),
        lambda r: A.hooks(r, action="install", harness="cursor", agent="bob"),
        lambda r: A.onboard_run(r, stage="harness", apply=True, accept=["claude"], agent="bob"),
        lambda r: A.companions_add(r, A.Registration(ids="codeguide", force=True), agent="bob"),
    ],
    ids=["hooks-claude", "hooks-harness", "hooks-cursor", "onboard", "companions"],
)
def test_every_other_install_verb_refuses_an_agent_too(bare, act):
    before = files(bare)
    out = act(bare)
    assert out.exit == 3
    assert "consent" in out.reason
    assert files(bare) == before


# --- a person's own command is the consent, and is recorded ----------------------------


def test_a_persons_hooks_install_adds_to_what_was_consented(bare):
    out = A.hooks(bare, action="install", harness="cursor")
    assert out.exit == 0 and consents(bare) == {"hooks.json": True}
    out = A.hooks(bare, action="install", claude=True)
    assert out.exit == 0 and consents(bare) == {"hooks.json": True, "settings.json": True}
    assert out.data["message"].endswith(
        "recorded your consent to write settings.json ([adapters].managed_files_consent)"
    )


def test_a_write_that_was_refused_records_no_consent(bare):
    (bare / SETTINGS).write_text("{ not json")
    out = A.hooks(bare, action="install", claude=True)
    assert out.exit == 1
    assert consents(bare) == {}


# --- the operator's answer lets the agent go on, once per kind ----------------------------


def test_a_kind_consented_to_is_not_asked_about_again(bare):
    assert run_cli(bare, "config", "--set", FC.KEY, '{ "settings.json" = true }')[0] == 0
    assert A.hooks(bare, action="install", harness="claude", agent="bob").exit == 0
    assert A.hooks(bare, action="install", harness="qwen", agent="bob").exit == 0  # same kind
    assert A.hooks(bare, action="install", harness="cursor", agent="bob").exit == 3


def test_a_recorded_no_stops_a_person_too(bare):
    assert run_cli(bare, "config", "--set", FC.KEY, '{ "settings.json" = false }')[0] == 0
    before = files(bare)
    out = A.hooks(bare, action="install", claude=True)
    assert out.exit == 3 and "settings.json" in out.reason
    assert files(bare) == before


# --- what is there already was consented to ---------------------------------------------


def test_uninstall_needs_no_consent(bare):
    assert A.hooks(bare, action="uninstall", claude=True, agent="bob").exit == 0


def test_a_mention_of_ddflow_is_not_an_entry(bare):
    assert not FC.holds_ours(bare / SETTINGS)
    (bare / SETTINGS).write_text('{"enabledMcpjsonServers": ["ddflow"]}')
    assert FC.holds_ours(bare / SETTINGS)


@pytest.mark.parametrize(
    "text",
    [
        '{"mcpServers": {"other": {"command": "x", "env": {"ddflow": {"TOKEN": "1"}}}}}',
        '{"permissions": {"ddflow": {"allow": true}}}',
        '{"permissions": {"enabledMcpjsonServers": ["ddflow"]}}',
    ],
)
def test_the_name_somewhere_else_in_the_file_is_not_an_entry(bare, text):
    (bare / SETTINGS).write_text(text)
    assert not FC.holds_ours(bare / SETTINGS)
