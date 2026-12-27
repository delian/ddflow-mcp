"""B-upgrade.6-notice: the session-start upgrade notice and the `[upgrade].auto` policy.

Decision D-upgrade-auto-check: after ddflow is upgraded, the first session start on a machine
says so in ONE line -- once per version on this machine -- and with the shipped default writes
nothing. `safe` also applies the non-destructive categories (hooks, instructions) after a
backup; `off` says nothing. The project here is one a real ddflow 0.1.3 built
(tests/fixtures/releases/0.1.3), so the running ddflow is genuinely newer than the project.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from _consent import grant
from conftest import run_cli

from ddflow.core.model import State
from ddflow.services import upgrade_notice as UN

OLD = Path(__file__).parent / "fixtures" / "releases" / "0.1.3" / "project"
LINE = "Upgraded ddflow"


@pytest.fixture
def old(tmp_path: Path) -> Path:
    """The 0.1.3-built project, as a git repository with one commit."""
    r = tmp_path / "old"
    shutil.copytree(OLD, r)
    grant(r, "settings.json")  # an agent applies these upgrades, with the operator's consent
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "old"], check=True)
    return r


def _start(repo: Path) -> str:
    code, out, err = run_cli(repo, "hooks", "session-start")
    assert code == 0, err
    return out


def _totals(repo: Path) -> dict[str, int]:
    _code, out, _err = run_cli(repo, "--json", "upgrade")
    return {k: len(v) for k, v in json.loads(out)["categories"].items()}


def test_the_default_is_check() -> None:
    from ddflow.config import Config

    assert Config().upgrade.auto == "check"


def test_the_notice_appears_once_not_twice(old: Path) -> None:
    first = _start(old)
    assert LINE in first and "ddflow upgrade --plan" in first
    assert first.count(LINE) == 1
    assert LINE in _start(old), (
        "repeated while the project is behind (B-upgrade-proposal-announced-once)"
    )
    marker = json.loads((old / ".ddflow" / "local" / "upgrade-notice.json").read_text())
    assert marker["version"] and LINE in marker["said"]


def test_check_applies_nothing(old: Path) -> None:
    before = _totals(old)
    status = subprocess.run(
        ["git", "-C", str(old), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert LINE in _start(old)
    assert _totals(old) == before, "check only says it: no category of the plan moved"
    after = subprocess.run(
        ["git", "-C", str(old), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert after == status


def test_off_prints_nothing_and_leaves_no_marker(old: Path) -> None:
    run_cli(old, "config", "upgrade.auto", "off")
    assert LINE not in _start(old)
    assert not (old / ".ddflow" / "local" / "upgrade-notice.json").exists()


def test_safe_applies_hooks_and_instructions_only_after_a_backup(old: Path) -> None:
    run_cli(old, "config", "upgrade.auto", "safe")
    before = _totals(old)
    assert before["hooks"] and before["instructions"] and before["config"]
    out = _start(old)
    assert LINE in out and "applied hooks and instructions" in out and "backup" in out
    after = _totals(old)
    assert after["hooks"] == 0 and after["instructions"] == 0
    assert after["config"] == before["config"], "config defaults are the operator's"
    assert any((old / ".ddflow" / "backups").iterdir()), "the originals were saved first"
    assert LINE in _start(old), "the project is still behind (config is the operator's)"


def test_a_project_that_is_up_to_date_hears_nothing(repo: Path) -> None:
    assert run_cli(repo, "init")[0] == 0
    assert LINE not in _start(repo)


def test_a_new_version_is_said_again(old: Path) -> None:
    _start(old)
    marker = old / ".ddflow" / "local" / "upgrade-notice.json"
    marker.write_text(json.dumps({"version": "0.0.1", "said": "x"}))
    assert LINE in _start(old), "the marker names an older version: this one is news"


def test_an_unwritable_marker_costs_only_a_repeat(old: Path) -> None:
    (old / ".ddflow" / "local").mkdir(parents=True, exist_ok=True)
    (
        old / ".ddflow" / "local" / "upgrade-notice.json"
    ).mkdir()  # a directory: not writable as a file
    assert LINE in _start(old)  # never raises, never fails the hook


# --- the stale MCP server ---------------------------------------------------------------------


def _state(highest: str = "") -> State:
    st = State()
    st.ddflow_versions = {highest: {"agents": [], "at": "", "install": ""}} if highest else {}
    return st


def test_a_server_older_than_the_installed_package_says_restart() -> None:
    note = UN.stale_server_note(_state(), running="0.1.9", installed="0.1.10")
    assert "restart the server" in note and "0.1.9" in note and "0.1.10" in note
    assert "installed package" in note


def test_a_server_older_than_the_log_alone_says_nothing() -> None:
    """Nothing newer is installed: a restart would run the same code (B3f7d0f7bf3)."""
    assert UN.stale_server_note(_state("0.1.12"), running="0.1.9", installed="0.1.9") == ""
    assert UN.stale_facts(_state("0.1.12"), running="0.1.9", installed="0.1.9")["reexec"] is False


def test_the_newest_version_wins_the_note() -> None:
    note = UN.stale_server_note(_state("0.1.12"), running="0.1.9", installed="0.1.10")
    assert "0.1.12" in note and "this project's log" in note and "0.1.10" not in note


@pytest.mark.parametrize(
    ("running", "installed", "highest"),
    [
        ("0.1.10", "0.1.10", ""),
        ("0.1.10", "0.1.9", "0.1.9"),
        ("", "0.1.10", ""),
        ("0.1.10", "", ""),
    ],
)
def test_a_current_server_says_nothing(running: str, installed: str, highest: str) -> None:
    assert UN.stale_server_note(_state(highest), running=running, installed=installed) == ""


# --- the brief and the MCP surfaces ---------------------------------------------------------


def test_the_brief_leads_with_the_notice_until_the_project_is_upgraded(old: Path) -> None:
    code, out, _err = run_cli(old, "brief")
    assert code == 0 and out.lstrip().startswith(LINE)
    assert run_cli(old, "brief")[1].lstrip().startswith(LINE), "B-upgrade-proposal-announced-once"
    assert LINE in _start(old), "the hook and the brief share one marker, repeated while behind"


def test_the_mcp_handshake_says_it_once(old: Path) -> None:
    from ddflow.surfaces.mcp import Server

    run_cli(old, "config", "upgrade.on_start", "off")  # the start report would speak first
    first = Server(old)._dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )["result"]["instructions"]
    assert LINE in first and first.rstrip().endswith("`ddflow upgrade --plan`")
    again = Server(old)._dispatch(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )["result"]["instructions"]
    assert LINE not in again


def test_a_stale_server_says_restart_once(old: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ddflow.services import upgrade_notice as un
    from ddflow.surfaces import mcp

    monkeypatch.setattr(un, "installed_version", lambda: "99.0.0")
    server = mcp.Server(old)
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "ddflow_status", "arguments": {}},
    }
    texts = [c["text"] for c in server._dispatch(call)["result"]["content"]]
    assert any("restart the server" in t and "99.0.0" in t for t in texts)
    again = [c["text"] for c in server._dispatch(call)["result"]["content"]]
    assert not any("restart the server" in t for t in again), "said once per server"


def test_a_broken_instruction_template_still_carries_the_notice(old: Path) -> None:
    """The handshake falls back to a plain message when the template cannot load, and the
    upgrade may be exactly why: the notice rides on both paths."""
    from ddflow.surfaces.mcp import Server

    run_cli(old, "config", "upgrade.on_start", "off")  # the start report would speak first
    run_cli(old, "config", "prompts.mcp_instructions", "no/such/template.md")
    text = Server(old)._dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})[
        "result"
    ]["instructions"]
    assert "could not be loaded" in text, "the fallback path was taken"
    assert LINE in text


def test_a_stale_server_neither_repeats_the_line_nor_moves_the_marker_back(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server started before the upgrade still runs the OLD code: its version is older than
    the one the marker holds."""
    import ddflow

    assert LINE in _start(old)
    marker = old / ".ddflow" / "local" / "upgrade-notice.json"
    told = json.loads(marker.read_text())["version"]
    monkeypatch.setattr(ddflow, "__version__", "0.0.2")
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    cfg = Config.load(old)
    log = EventLog(old, log_cfg=cfg.log)
    assert UN.line(old, log, cfg, fold(log.read_all(), strict=False)) == ""
    assert json.loads(marker.read_text())["version"] == told, "the marker never moves back"
