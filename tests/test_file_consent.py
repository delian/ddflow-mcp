"""ddflow asks before the FIRST write of a file it shares with other tools (operator answer
Q4e44982571; D-adapters-answers-2): a person's own install is the consent and is recorded, an
agent needs the operator's approval, a file that already holds ddflow's entries was consented to.
"""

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
from ddflow.core.handlers.asks import asks_of
from ddflow.services import file_consent as FC
from ddflow.services import harnessreg as HR
from ddflow.services.adopt import adopt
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


# --- an agent is refused before anything is written ------------------------------------


def test_an_agents_adopt_is_refused_and_writes_nothing(bare):
    before = files(bare)
    code, out, err = run_cli(bare, "--agent", "bob", "adopt", "--agents", "claude")
    assert code == 3, out + err
    for name in (SETTINGS, ".mcp.json", "AGENTS.md", "CLAUDE.md"):
        assert name in out + err
    assert "--approval request" in out + err
    assert files(bare) == before
    assert "Initialised" not in out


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


def test_a_call_over_mcp_is_an_agents(bare):
    from ddflow.services.identity import via_mcp

    with via_mcp():
        out = setup(bare, A.Adoption(agents="claude"))
    assert out.exit == 3 and "consent" in out.reason


def test_a_command_that_cannot_work_says_so_and_does_not_ask(bare):
    before = files(bare)
    out = setup(bare, A.Adoption(agents="claude,nosuch"), agent="bob")
    assert out.exit == 1 and "nosuch" in out.reason and "consent" not in out.reason
    out = setup(bare, A.Adoption(agents="claude", refresh_docs=True), agent="bob")
    assert out.exit == 1 and "has not been adopted" in out.reason
    assert files(bare) == before


def test_a_docs_refresh_does_not_put_the_block_back_unasked(bare):
    assert run_cli(bare, "adopt", "--agents", "codex")[0] == 0
    (bare / ".ddflow/config.toml").write_text("")  # an install from before consents were recorded
    setup(bare, A.Adoption(refresh_docs=True), agent="bob")
    (bare / "AGENTS.md").write_text("# the project's own\n")
    out = setup(bare, A.Adoption(refresh_docs=True), agent="bob")
    assert out.exit == 3 and "AGENTS.md" in out.reason
    assert (bare / "AGENTS.md").read_text() == "# the project's own\n"
    assert setup(bare, A.Adoption(refresh_docs=True, plan=True), agent="bob").exit == 0


# --- a person's own command is the consent, and is recorded ----------------------------


def test_a_persons_adopt_is_the_consent_and_is_recorded(bare):
    code, out, err = run_cli(bare, "adopt", "--agents", "claude")
    assert code == 0, err
    assert consents(bare) == {
        "settings.json": True,
        ".mcp.json": True,
        "AGENTS.md": True,
        "CLAUDE.md": True,
    }
    assert "recorded your consent" in out
    again = files(bare)
    assert run_cli(bare, "adopt", "--agents", "claude")[0] == 0
    assert files(bare) == again  # nothing asked, nothing recorded twice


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


def test_the_command_the_refusal_names_is_the_way_on(bare):
    out = setup(bare, A.Adoption(agents="claude"), agent="bob")
    literal = out.reason.split(f"--set {FC.KEY} '")[1].split("'")[0]
    asked = run_cli(
        bare, "--agent", "bob", "config", "--set", FC.KEY, literal, "--approval", "request"
    )
    qid = next(w for w in (asked[1] + asked[2]).split() if w.startswith("Q"))
    digest = asks_of(_load(bare, "")[2])[qid]["digest"]
    assert run_cli(bare, "approvals", "approve", qid, "--digest", digest)[0] == 0
    code, o, e = run_cli(
        bare, "--agent", "bob", "config", "--set", FC.KEY, literal, "--approval", qid
    )
    assert code == 0, o + e
    assert setup(bare, A.Adoption(agents="claude"), agent="bob").exit == 0
    assert "ddflow" in json.loads((bare / ".mcp.json").read_text())["mcpServers"]
    config = (bare / ".ddflow/config.toml").read_text()  # the starter, with the answer in it
    assert config.startswith("# ddflow configuration") and consents(bare)["settings.json"] is True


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


def test_an_existing_install_goes_on_without_a_recorded_consent(bare):
    assert run_cli(bare, "adopt", "--agents", "claude,cursor,aider,qwen,codex")[0] == 0
    (bare / ".ddflow/config.toml").write_text("")
    out = setup(bare, A.Adoption(agents="claude,cursor,aider,qwen,codex"), agent="bob")
    assert out.exit == 0, out.reason
    assert A.hooks(bare, action="install", claude=True, agent="bob").exit == 0
    assert consents(bare) == {}  # an agent's run records nothing


def test_uninstall_needs_no_consent(bare):
    assert A.hooks(bare, action="uninstall", claude=True, agent="bob").exit == 0


def test_a_mention_of_ddflow_is_not_an_entry(bare):
    assert not FC.holds_ours(bare / SETTINGS)
    (bare / "AGENTS.md").write_text("We use ddflow here.\n")
    assert not FC.holds_ours(bare / "AGENTS.md")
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


def test_an_upgrade_sees_a_settings_file_that_is_a_link(bare, tmp_path):
    outside = tmp_path / "dotfiles.json"
    outside.write_text("{}")
    (bare / SETTINGS).unlink()
    (bare / SETTINGS).symlink_to(outside)
    item = {"id": "hooks:missing:claude:session-start", "category": "hooks", "paths": [SETTINGS]}
    log, cfg, _st = _load(bare, "bob")
    rec = UA._execute(bare, log, cfg, [item], "bob")
    assert [r["status"] for r in rec] == [UA.REFUSED]
    assert outside.read_text() == "{}"


def test_scratch_is_only_a_directory_with_nothing_in_it(bare, tmp_path):
    before = files(bare)
    assert setup(bare, A.Adoption(agents="claude", scratch=True), agent="bob").exit == 3
    assert files(bare) == before
    new = tmp_path / "new"
    git(tmp_path, "init", "-q", str(new))
    assert setup(new, A.Adoption(agents="claude", scratch=True), agent="bob").exit == 0


def test_an_upgrade_step_that_would_write_first_is_refused_to_an_agent(bare):
    item = {"id": "hooks:missing:claude:session-start", "category": "hooks", "paths": [SETTINGS]}
    log, cfg, _st = _load(bare, "bob")
    before = (bare / SETTINGS).read_bytes()
    rec = UA._execute(bare, log, cfg, [item], "bob")
    assert [r["status"] for r in rec] == [UA.REFUSED] and "consent" in rec[0]["detail"]
    assert (bare / SETTINGS).read_bytes() == before
    rec = UA._execute(bare, log, cfg, [item], "")
    assert [r["status"] for r in rec] == [UA.APPLIED]
    assert consents(bare) == {"settings.json": True}


def test_a_rehearsals_copy_gets_every_consent_but_a_recorded_no(bare):
    assert run_cli(bare, "config", "--set", FC.KEY, '{ "settings.json" = false }')[0] == 0
    FC.consent_in_copy(bare)
    assert consents(bare).pop("settings.json") is False
    assert {k for k, v in consents(bare).items() if v} == {
        FC.kind(r) for r in FC.shared_files()
    } - {"settings.json"}


# --- the list of files cannot fall behind the writers -------------------------------------


@pytest.mark.parametrize("agent", HR.ids())
def test_adopt_writes_no_shared_file_the_check_does_not_know(tmp_path, agent):
    p = tmp_path / "p"
    p.mkdir()
    git(p, "init", "-q")
    listed = set(FC.adopt_files(p, [agent]))
    try:
        adopt(p, [agent])
    except ValueError:
        pytest.skip(f"{agent} is not adoptable")
    git_files = {".gitignore", ".gitattributes"}  # lines git needs, not another tool's settings
    wrote = {
        r
        for r in files(p)
        if not FC._own(r) and not r.startswith("docs/ddflow/") and r not in git_files
    }
    whole = {r for r in wrote if "ddflow:begin commands/" in (p / r).read_text()}
    whole |= {r for r in wrote if "ddflow:begin skills/" in (p / r).read_text()}
    whole |= {r for r in wrote if "ddflow:begin agents/" in (p / r).read_text()}
    assert wrote - whole <= listed
    assert all(FC.holds_ours(p / r) for r in wrote - whole)
