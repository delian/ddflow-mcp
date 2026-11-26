"""[daemon] record-policy declarations use the common configuration surfaces."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from conftest import run_cli

from ddflow.config import Config
from ddflow.config_sections._docs import DECLARED
from ddflow.surfaces.mcp import Server


def test_daemon_defaults_are_disabled_and_scheduler_default_is_unchanged():
    cfg = Config()

    assert cfg.daemon.enabled is False
    assert cfg.daemon.restart_max == 3
    assert cfg.daemon.restart_window_s == 60
    assert cfg.scheduler.tick == "lazy"


def test_knobs_are_declared_for_the_common_config_routes():
    assert set(DECLARED) >= {
        "daemon.enabled",
        "daemon.restart_max",
        "daemon.restart_window_s",
    }
    assert all(DECLARED[key].doc for key in DECLARED if key.startswith("daemon."))


def test_cli_config_changes_only_local_record_settings(repo):
    code, _out, err = run_cli(
        repo,
        "config",
        "--local",
        "daemon.restart_max",
        "0",
        agent="agent-a",
    )
    assert code == 0, err
    code, out, err = run_cli(repo, "config", "--explain", "--filter", "daemon.")
    assert code == 0, err
    explain = json.loads(out) if out.lstrip().startswith(("{", "[")) else out
    assert "daemon.restart_max" in str(explain)

    cfg = Config.load(repo)
    assert cfg.daemon.restart_max == 0
    assert cfg.daemon.enabled is False
    assert cfg.scheduler.tick == "lazy"


def test_mcp_config_write_is_reversible_without_launching(repo):
    def configure(**arguments):
        reply = Server(repo).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ddflow_configure", "arguments": arguments},
            }
        )
        assert "result" in reply, reply
        assert not reply["result"].get("isError"), reply

    configure(set="daemon.enabled", value="true", local=True)
    assert Config.load(repo).daemon.enabled is True
    configure(set="daemon.enabled", value="false", local=True)
    cfg = Config.load(repo)
    assert cfg.daemon.enabled is False
    assert cfg.scheduler.tick == "lazy"


def test_upgrade_fragments_preserve_disabled_startup():
    root = Path(__file__).parent.parent
    expected = {"enabled": False, "restart_max": 3, "restart_window_s": 60}
    for name, default in expected.items():
        path = root / f"ddflow/templates/upgrade/unreleased/knob_added.daemon.{name}.toml"
        change = tomllib.loads(path.read_text())["change"][0]
        assert json.loads(change["new"]) == default
        assert change["impact"] == "additive"
        assert "no" in change["effect"].lower() and "launch" in change["effect"].lower()
