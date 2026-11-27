"""P-spawn.prompt: the master-side instruction that teaches any agent to delegate through ddflow.

Four ways, one text: the `delegate` workflow command (MCP prompt `delegate`, `ddflow prompts get
delegate`, the project override `.ddflow/prompts/commands/delegate.md`) and the `ddflow-delegate`
skill `adopt` writes into every harness's own skills directory from that same rendering. The
README's delegate table is rendered from the descriptors and the spawn facts.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli

from ddflow.services import harnessreg as HR
from ddflow.services import prompts as P
from ddflow.services.adopt import _skills as SK
from ddflow.surfaces import delegate_table as DT
from ddflow.surfaces.declared import spawn as SPAWN_DECL

README = Path(__file__).resolve().parents[1] / "README.md"
ROUTES = ("run", "native", "process", "manual")


def test_delegate_is_a_shipped_workflow_command_with_a_scope():
    assert "delegate" in P.COMMANDS
    title, _desc, params = P.COMMANDS["delegate"]
    assert title and params == ["scope"]


def test_the_rendered_command_teaches_every_route_and_the_spawn_verbs(tmp_path):
    text = P.render_command("delegate", tmp_path)
    assert "{{" not in text and "{%" not in text
    for route in ROUTES:
        assert f"`{route}`" in text, route
    for call in ("spawn --plan", "--master auto", "spawn --run --template", "spawn status",
                 "spawn stop", "ddflow_spawn"):  # fmt: skip
        assert call in text, call
    assert "operator" in text and "force flag" in text  # person-only acts are named as such


def test_the_command_names_only_spawn_arguments_the_tool_declares(tmp_path):
    """Every `ddflow_spawn` argument the prompt tells an agent to pass exists on the tool."""
    declared = {p.name for c in SPAWN_DECL.COMMANDS for p in c.params}
    text = P.render_command("delegate", tmp_path)
    used = set()
    for call in re.findall(r"`ddflow_spawn ([^`]*)`", text):
        used |= {tok.split("=", 1)[0] for tok in re.split(r"[\s,]+", call) if tok}
    assert {"plan", "worker", "model", "item", "master"} <= used, used  # the planning call
    assert used <= declared, used - declared


def test_a_scope_reaches_the_text(tmp_path):
    text = P.render_command("delegate", tmp_path, {"scope": "X-9 to kilo"})
    assert "X-9 to kilo" in text


def test_the_mcp_prompt_list_offers_it(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "--json", "prompts", "list")
    assert code == 0, err
    assert "delegate" in out


# --- the skill ------------------------------------------------------------------------------


def _skill_harnesses() -> list[str]:
    return [h.id for h in HR.load() if SK.skill_path(h.id)]


def test_every_harness_with_a_skills_dir_gets_a_skill_path():
    ids = _skill_harnesses()
    assert {"claude", "kilo", "opencode", "hermes"} <= set(ids), ids
    assert SK.skill_path("aider") == ""  # `[skills] none = true`


def test_adopt_writes_the_skill_from_the_rendered_command_and_refreshes_it(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "adopt", "--agents", "claude,kilo")
    assert code == 0, out + err
    for hid in ("claude", "kilo"):
        path = repo / SK.skill_path(hid)
        text = path.read_text("utf-8")
        assert text.startswith(f"---\nname: {SK.SKILL}\ndescription: "), text[:120]
        meta = yaml.safe_load(text.split("---\n")[1])  # what a skill loader parses
        assert meta["name"] == SK.SKILL and "ddflow spawn" in meta["description"], meta
        assert "spawn --plan" in text and "{{" not in text
    # idempotent: a second adopt reports the file current and leaves it as it was
    before = (repo / SK.skill_path("claude")).read_text("utf-8")
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 0 and (repo / SK.skill_path("claude")).read_text("utf-8") == before


def test_a_project_override_of_the_command_changes_the_skill(repo):
    run_cli(repo, "init")
    d = repo / ".ddflow" / "prompts" / "commands"
    d.mkdir(parents=True, exist_ok=True)
    (d / "delegate.md").write_text("Our own delegate rule: ask the lead first.\n")
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 0, out + err
    assert "ask the lead first" in (repo / SK.skill_path("claude")).read_text("utf-8")


def test_an_operator_skill_of_the_same_name_is_kept(repo):
    run_cli(repo, "init")
    path = repo / SK.skill_path("claude")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nname: ddflow-delegate\ndescription: mine\n---\nmy own text\n")
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 0, out + err
    assert path.read_text("utf-8").endswith("my own text\n") and "kept" in out


# --- the README table -------------------------------------------------------------------------


def test_the_readme_delegate_table_is_what_the_descriptors_render():
    """When this fails a descriptor or a spawn fact changed: `ddflow pins regenerate --only
    readme-delegate`."""
    text = README.read_text("utf-8")
    assert text.count(f"<!-- ddflow:begin {DT.REGION} sha=") == 1
    assert not DT.hand_edited(text)
    assert DT.replace(text, DT.render()) == text, "README.md's delegate table is stale"


def test_the_readme_table_has_a_row_per_descriptor_and_names_the_blocking_calls():
    block = DT.render()
    for h in HR.load():
        assert f"| `{h.id}` |" in block, h.id
    kilo = next(r for r in DT.rows() if r[1] == "kilo")
    assert kilo[2] == DT.LANE and "blocks the master" in kilo[3] and "ddflow spawn" in kilo[4]


def test_a_blocking_fact_nobody_read_is_said_so_not_left_blank():
    unknown = [
        r for r in DT.rows() if DT.native_call(r[1])[0] and DT.native_call(r[1])[1] == "unknown"
    ]
    if not unknown:
        pytest.skip("no descriptor records a native call with unknown blocking")
    for title, _hid, _route, call, avoid in unknown:  # every such row, not the first witness
        assert "blocking not on record" in call and "prefer `ddflow spawn`" in avoid, title


def test_a_project_descriptor_override_moves_or_drops_the_skill(repo):
    run_cli(repo, "init")
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    shipped = (Path(HR.__file__).resolve().parents[1] / "harnesses" / "claude.toml").read_text()
    (d / "claude.toml").write_text(
        shipped.replace('dir = ".claude/skills"', 'dir = ".custom/skills"')
    )
    assert SK.skill_path("claude", repo) == f".custom/skills/{SK.SKILL}/SKILL.md"
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 0, out + err
    assert (repo / ".custom" / "skills" / SK.SKILL / "SKILL.md").exists()
    assert not (repo / ".claude" / "skills" / SK.SKILL).exists()
    (d / "claude.toml").write_text(
        shipped.replace('[skills]\ndir = ".claude/skills"', "[skills]\nnone = true")
    )
    assert SK.skill_path("claude", repo) == ""
    moved = repo / ".custom" / "skills" / SK.SKILL / "SKILL.md"
    moved.unlink()  # so a re-adopt that still wrote it (anywhere) would show
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 0, out + err
    assert SK.SKILL not in out  # nothing written, nothing refused: the agent has no skills
    assert not moved.exists() and not (repo / ".claude" / "skills" / SK.SKILL).exists()


@pytest.mark.parametrize("kind", ["relative", "absolute"])
def test_a_skills_dir_outside_the_project_is_refused_and_nothing_written(repo, tmp_path, kind):
    run_cli(repo, "init")
    outside = tmp_path / "escape"  # beside the project, inside this test's own tmp dir
    bad = "../escape" if kind == "relative" else str(outside)
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    shipped = (Path(HR.__file__).resolve().parents[1] / "harnesses" / "claude.toml").read_text()
    (d / "claude.toml").write_text(shipped.replace('dir = ".claude/skills"', f'dir = "{bad}"'))
    out = SK.write_delegate_skill(repo, "claude")
    assert len(out) == 1 and out[0].startswith("SKIPPED") and "inside the project" in out[0]
    assert not outside.exists()


@pytest.mark.parametrize("harness", ["claude", "kilo", "opencode", "hermes"])
def test_the_four_any_to_any_workers_are_supervised_lanes(harness):
    assert DT.worker_route(harness) == DT.LANE
