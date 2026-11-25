"""Hermes Agent (Nous Research) as data (HR-descriptor): `ddflow/harnesses/hermes.toml` says what the
vendor's docs said on the date it was read, marks what no one has checked and never guesses.

Decision D-hermes-and-memory-answers-2026-11-24: Hermes is driven as a WORKER LANE first and nothing
is installed without a separate consent, so every fact here comes from documentation (the `[facts]`
overlay says which page and when) and every fixture is written from the docs (`recorded: false`).
The three-valued rule holds: a value, `none = true`, or absent for not verified."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from ddflow.api import harness as H
from ddflow.services import facts as FX
from ddflow.services import harnessreg as HR
from ddflow.services import hookio

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "harness" / "hermes"
DOCS = "https://hermes-agent.nousresearch.com/docs/"


def _h() -> HR.Harness:
    h = HR.get("hermes")
    assert h is not None, "ddflow/harnesses/hermes.toml does not exist"
    return h


def test_hermes_is_a_shipped_descriptor_with_a_unique_rank_and_its_delta_note():
    h = _h()
    assert (h.id, h.family, h.title) == ("hermes", "hermes", "Hermes Agent (Nous Research)")
    ranks = [x.rank for x in HR.load()]
    assert ranks.count(h.rank) == 1 and h.rank == max(ranks)  # the next free rank, not a reuse
    assert (ROOT / "ddflow/templates/drivers/deltas" / h.delta).is_file()


def test_the_instruction_files_are_the_one_first_match_order_and_ddflows_block_can_be_shadowed():
    i = _h().instructions
    assert i.reads == (
        ".hermes.md",
        "HERMES.md",
        "AGENTS.override.md",
        "AGENTS.md",
        "CLAUDE.md",
        ".cursorrules",
    )
    assert (i.agents_md, i.claude_md) == ("conditional", "fallback")
    assert not i.native_path  # a .hermes.md of ddflow's would itself shadow the project's AGENTS.md
    note = _h().facts["instructions.reads"]["note"]
    for name in (".hermes.md", "HERMES.md", "AGENTS.override.md"):
        assert name in note
    assert "shadow" in note.lower() and "AGENTS.md" in note and "CLAUDE.md" in note
    delta = (ROOT / "ddflow/templates/drivers/deltas/hermes.md").read_text()
    assert "shadow" in delta.lower() and "AGENTS.override.md" in delta and "HERMES.md" in delta


def test_mcp_is_only_in_the_users_config_yaml_so_no_flag_and_no_project_file():
    h = _h()
    assert (h.mcp.path, h.mcp.shape) == ("", "none")
    assert "config.yaml" in h.mcp.note and "mcp_servers" in h.mcp.note
    assert h.headless.mcp_flag == ""
    assert "headless.mcp_flag" not in h.given  # ABSENT: HR-lane-mcp-inject is the next task
    assert "headless.mcp_flag" in " ".join(h.verified.unverified) or any(
        "mcp_flag" in u or "config.yaml" in u for u in h.verified.unverified
    )


def test_headless_is_what_the_cli_reference_documents_and_nothing_more():
    hl = _h().headless
    assert hl.argv[:4] == ("hermes", "chat", "--oneshot", "-Q")
    assert (hl.model_flag, hl.output_flag, hl.output_format) == ("-m", "--format", "stream-json")
    assert (hl.resume_flag, hl.max_turns_flag) == ("--resume", "--max-turns")
    assert hl.exit_codes["0"] and hl.exit_codes["130"] and hl.exit_codes["1"]
    assert "75" not in hl.exit_codes  # 75 is for a kanban worker only, not a lane
    # the effort flag WAS documented for cron jobs only, then probed for chat (p06-reasoning, 2026-11-24)
    assert hl.effort_flag == "--reasoning" and _h().facts["headless.effort_flag"]["s"] == "verified"


def test_hooks_are_the_documented_shell_hooks_not_installed_by_ddflow():
    h = _h()
    hk = h.hooks
    assert (hk.style, hk.block) == ("claude", "exit2")
    assert hk.file == "~/.hermes/config.yaml"
    assert hk.events == {
        "session_start": "on_session_start",
        "pre_tool": "pre_tool_call",
        "post_tool": "post_tool_call",
        "session_end": "on_session_end",
    }
    assert hk.inject == ()  # only pre_llm_call can add context, and it is not a canonical event
    from ddflow.services import hookwriters as HW

    assert HW.specs(h) == ()  # no YAML writer: ddflow installs nothing into config.yaml
    assert "YAML" in HW.unsupported(h) or "JSON" in HW.unsupported(h)
    assert H.event_level(h, "pre_compact") != H.NATIVE and H.event_level(h, "prompt") != H.NATIVE


def test_every_fact_value_has_a_source_a_date_and_a_version_range_and_unknowns_say_so():
    h = _h()
    assert h.facts, "no [facts] overlay"
    for key, fact in h.facts.items():
        assert not FX.problems(f"facts.{key}", fact), (key, fact)
        assert fact["s"] in ("documented", "unverified", "none", "verified"), key
        if fact["s"] == "verified":
            # only a probe run (HR-probes, a throwaway container, 2026-11-24) may say verified: the
            # source is its saved fixture, which exists, and the fact names the command and who ran it
            assert fact["src"].startswith("probe: tests/fixtures/harness/hermes/probes/"), key
            fixture = Path(__file__).parent.parent / fact["src"].removeprefix("probe: ")
            assert fixture.is_file(), (key, fixture)
            assert fact.get("probe") and fact.get("by"), key
        else:
            assert fact["src"].startswith(
                (
                    "https://hermes-agent.nousresearch.com/",
                    "https://github.com/NousResearch/",
                    "docs/ddflow/research/hermes-probes.md",
                )
            ), key
        assert date.fromisoformat(fact["d"]) <= date.today(), key
        assert fact.get("ver") == "0.23.3" and fact.get("versions", "").startswith("<"), (
            key
        )  # pre-1.0: pinned
    assert any(f["s"] == "unverified" for f in h.facts.values())


def test_what_was_not_checked_is_listed_never_credited():
    h = _h()
    assert h.plugin is None and h.commands is None and h.worktrees is None and h.subagents is None
    assert h.env is None or not h.env.session_id  # no documented session-id variable
    assert (
        h.detect.client_names == () and h.detect.env == () and h.detect.process_names == ("hermes",)
    )
    text = " ".join(h.verified.unverified)
    for needle in (
        "clientInfo",
        "session id",
        "version",
        "config.yaml",
        "--in",
        "effort",
        "state.db",
    ):
        assert needle in text, needle
    assert h.verified.date == "2026-11-24" and any(s.startswith(DOCS) for s in h.verified.sources)


def test_spawn_native_and_acp_facts_are_what_the_docs_state():
    values = _h().reserved["spawn"].values
    assert values["native.tool"] == "delegate_task" and values["native.blocking"] == "yes"
    assert "native.steer" not in values and "native.abort" not in values  # not verified: left out
    assert _h().reserved["acp"].values["command"] == "hermes acp"
    assert _h().caps.subagent_depth == 1


def test_the_lane_is_not_launchable_yet_by_design():
    """HR-lane-mcp-inject (the next task) adds the config-file MCP door; until then a lane is refused,
    and the descriptor says so by leaving mcp_flag out instead of faking one."""
    assert _h().headless.mcp_flag == "" and "{mcp_config}" not in " ".join(_h().headless.argv)


FIXTURE_EVENTS = ("session_start", "pre_tool", "post_tool", "session_end")


@pytest.mark.parametrize("event", FIXTURE_EVENTS)
def test_a_fixture_per_hook_event_round_trips_and_says_it_was_written_from_the_docs(event):
    fx = json.loads((FIXTURES / f"{event}.json").read_text())
    assert fx["_meta"]["recorded"] is False and fx["_meta"]["version"] == "unversioned"
    assert fx["_meta"]["source"].startswith("docs:") and DOCS in fx["_meta"]["source"]
    plan = hookio.plan_for("hermes")
    got = hookio.normalize(plan.normalizer, event, "hermes", json.dumps(fx["stdin"]))
    assert not got.malformed
    assert {k: getattr(got, k) for k in fx["expect"]} == fx["expect"]
    assert (
        fx["stdin"]["hook_event_name"] == _h().hooks.events[event]
    )  # the native name the docs give


def test_hermes_is_in_the_readme_table_of_supported_agents():
    readme = (ROOT / "README.md").read_text()
    assert "| Hermes Agent (Nous Research) | `hermes` |" in readme


def test_adopt_writes_the_rules_into_the_one_file_hermes_reads_and_installs_no_mcp_or_hook_file(
    repo,
):
    from conftest import run_cli

    assert run_cli(repo, "adopt", "--agents", "hermes")[0] == 0
    assert not (repo / ".mcp.json").exists() and not (repo / ".hermes.md").exists()
    assert (repo / "docs/ddflow/drivers/deltas/hermes.md").is_file()
