"""ZC-suspend: ZCode (the `glm` harness) is suspended, reversibly.

`[harness].suspended` (default `["glm"]`) lists harnesses ddflow neither offers nor writes
for. The descriptor stays; removing the id from the knob restores the old behaviour. Every
test that writes runs in a temp repository, never in the checkout under test.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import harness_suspend as HS
from ddflow.services import harnessreg
from ddflow.services.adopt import AGENT_TARGETS

ZCODE = ".zcode/config.json"


def _suspended_in(repo: Path) -> list[str]:
    return Config.load(repo).harness.suspended


def test_the_default_suspends_glm_and_keeps_the_descriptor():
    assert Config().harness.suspended == ["glm"]
    assert harnessreg.get("glm") is not None  # still loadable by name
    assert "glm" in AGENT_TARGETS  # the view over descriptors is complete


def test_adopting_every_agent_writes_no_zcode_config_and_says_suspended(repo):
    """The falsifier: before the suspension this wrote .zcode/config.json."""
    rc, out, err = run_cli(repo, "adopt")
    assert rc == 0, err
    assert not (repo / ZCODE).exists()
    assert not (repo / ".zcode").exists()
    assert "support is suspended" in out and "[harness].suspended" in out
    # no delta note for it either: it is not adopted
    assert not (repo / "docs/ddflow/drivers/deltas/zcode-glm.md").exists()
    # the others are written as before
    assert (repo / ".mcp.json").is_file()


def test_naming_the_suspended_agent_writes_nothing_and_exits_zero(repo):
    rc, out, err = run_cli(repo, "adopt", "--agents", "glm")
    assert rc == 0, err
    assert not (repo / ".zcode").exists()
    assert "support is suspended" in out
    assert "ddflow harness resume glm" in out
    # nothing at all is written: no rules row, no delta note, no hook
    assert not (repo / "AGENTS.md").exists() and not (repo / "docs").exists()
    assert not (repo / ".git/hooks/pre-commit").exists()


def test_resuming_restores_the_old_behaviour(repo):
    """Removing glm from the knob is the whole resume (both the CLI verb and the file)."""
    assert run_cli(repo, "init")[0] == 0
    rc, out, err = run_cli(repo, "harness", "resume", "glm")
    assert rc == 0, err + out
    assert _suspended_in(repo) == []
    rc, out, err = run_cli(repo, "adopt", "--agents", "glm")
    assert rc == 0, err
    data = json.loads((repo / ZCODE).read_text())
    assert "ddflow" in data["mcp"]["servers"]
    assert "suspended" not in out


def test_resume_by_a_plain_config_file_line(repo):
    assert run_cli(repo, "init")[0] == 0
    with (repo / ".ddflow" / "config.toml").open("a") as f:
        f.write("\n[harness]\nsuspended = []\n")
    rc, _out, err = run_cli(repo, "adopt", "--agents", "glm")
    assert rc == 0, err
    assert (repo / ZCODE).is_file()


def test_the_knob_is_settable_by_config_and_by_environment(repo):
    assert run_cli(repo, "init")[0] == 0
    rc, out, err = run_cli(repo, "config", "--set", "harness.suspended", '["glm", "qodo"]')
    assert rc == 0, err + out
    assert _suspended_in(repo) == ["glm", "qodo"]
    cfg = Config.load(repo, env={"DDFLOW_HARNESS_SUSPENDED": "[]"})
    assert cfg.harness.suspended == []


def test_a_bad_value_is_refused(repo):
    assert run_cli(repo, "init")[0] == 0
    rc, _out, _err = run_cli(repo, "config", "--set", "harness.suspended", '["Not An Id"]')
    assert rc != 0


def test_suspend_then_resume_another_harness(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "harness", "suspend", "qodo")[0] == 0
    assert _suspended_in(repo) == ["glm", "qodo"]
    rc, out, _err = run_cli(repo, "adopt", "--agents", "qodo")
    assert rc == 0
    assert not (repo / "mcp.json").exists()
    assert "support is suspended" in out and "ddflow harness resume qodo" in out
    assert run_cli(repo, "harness", "resume", "qodo")[0] == 0
    assert _suspended_in(repo) == ["glm"]
    rc, out, _err = run_cli(repo, "adopt", "--agents", "qodo")  # resumed: written again
    assert rc == 0 and (repo / "mcp.json").is_file() and "suspended" not in out
    # an id that is no harness is refused, not recorded
    rc, _out, _err = run_cli(repo, "harness", "suspend", "nonesuch")
    assert rc != 0
    assert _suspended_in(repo) == ["glm"]


def test_harness_list_shows_suspended_with_the_resume_line(repo):
    rc, out, err = run_cli(repo, "harness", "list")
    assert rc == 0, err
    row = next(ln for ln in out.splitlines() if ln.startswith("glm "))
    assert "SUSPENDED" in row
    assert "ddflow harness resume glm" in row
    assert "[harness].suspended" in row  # the reason: which knob suspends it
    claude = next(ln for ln in out.splitlines() if ln.startswith("claude "))
    assert "SUSPENDED" not in claude
    rc, out, _err = run_cli(repo, "--json", "harness", "list")
    rows = {r["id"]: r for r in json.loads(out)["harnesses"]}
    assert rows["glm"]["suspended"] is True and rows["claude"]["suspended"] is False
    assert rows["glm"]["resume"] == "ddflow harness resume glm"


def test_harness_show_names_the_suspension(repo):
    rc, out, _err = run_cli(repo, "harness", "show", "glm")
    assert rc == 0
    assert "suspended" in out.lower()


def test_doctor_notes_a_config_an_earlier_adopt_wrote(repo):
    (repo / ".zcode").mkdir()
    (repo / ZCODE).write_text('{"mcp": {"servers": {"ddflow": {"command": "uvx"}}}}\n')
    _rc, out, _err = run_cli(repo, "harness", "doctor")
    assert "glm" in out and ZCODE in out and "suspended" in out
    assert (repo / ZCODE).is_file()  # nothing deletes it


def test_companion_registration_leaves_a_suspended_agent_alone(repo):
    from ddflow.services import companions as CO

    assert run_cli(repo, "init")[0] == 0
    comp = next(c for c in CO.load(repo) if c.id == "context7")
    status, msg = CO.register(repo, comp, "glm")
    assert status == "refused" and "suspended" in msg
    assert not (repo / ".zcode").exists()


def test_suspended_helpers(repo):
    cfg = Config()
    assert HS.suspended_ids(cfg) == frozenset({"glm"})
    assert "[harness].suspended" in HS.note("glm")
    assert HS.default_suspended() == frozenset({"glm"})


def test_onboard_harness_says_suspended_and_does_nothing(repo):
    rc, out, err = run_cli(repo, "onboard", "harness", "--accept", "glm", "--apply")
    assert rc == 0, out + err
    assert "support is suspended" in out
    assert not (repo / ".zcode").exists()


def test_the_docs_refresh_leaves_a_suspended_agents_delta_alone(repo):
    """An earlier adopt left the ZCode delta note; a refresh must not rewrite it."""
    assert run_cli(repo, "adopt", "--agents", "claude")[0] == 0
    delta = repo / "docs/ddflow/drivers/deltas/zcode-glm.md"
    delta.write_text("# an old copy of the ZCode delta\n")
    rc, out, err = run_cli(repo, "adopt", "--refresh-docs")
    assert rc == 0, out + err
    assert delta.read_text() == "# an old copy of the ZCode delta\n"
    assert "support is suspended" in out
    # resumed, the same refresh rewrites it again
    assert run_cli(repo, "harness", "resume", "glm")[0] == 0
    assert run_cli(repo, "adopt", "--refresh-docs")[0] == 0
    assert delta.read_text() != "# an old copy of the ZCode delta\n"
