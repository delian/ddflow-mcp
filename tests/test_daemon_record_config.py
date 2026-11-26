"""[daemon] record-policy declarations use the common configuration surfaces."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

from conftest import run_cli

from ddflow.api import records as R
from ddflow.config import Config
from ddflow.config_sections._docs import DECLARED
from ddflow.core import outcome as O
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
    project_file = repo / ".ddflow" / "config.toml"
    project_before = project_file.read_bytes() if project_file.exists() else None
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
    project_after = project_file.read_bytes() if project_file.exists() else None
    assert project_after == project_before


def test_mcp_config_write_is_reversible_without_launching(repo, monkeypatch):
    real_popen = subprocess.Popen

    def permit_only_git(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args", ())
        program = Path(str(argv[0])).name if argv else ""
        if program != "git":
            raise AssertionError("unexpected non-git process launch")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", permit_only_git)
    monkeypatch.setattr("ddflow.services.jobs.launch", permit_only_git)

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


def test_record_show_exposes_configured_policy_as_inert_facts(repo):
    kind = R.KINDS["daemon"]
    fields = {"kind": "scheduler", "command": "declared only", "owner": "operator-a"}
    assert R.record_add(repo, kind, "policy", fields).exit == O.OK
    for key, value in (("daemon.enabled", "true"), ("daemon.restart_max", "0")):
        code, _out, err = run_cli(repo, "config", "--local", key, value)
        assert code == 0, err

    facts = R.record_show(repo, kind, "policy").data["daemon_facts"]

    assert facts["configured_policy"] == {
        "enabled": True,
        "restart_max": 0,
        "restart_window_s": 60,
    }
    assert facts["enablement_intent"] is False
    assert facts["launch_authorized"] is False
    assert facts["liveness"] == "stale_not_live"


def test_upgrade_fragments_preserve_disabled_startup():
    root = Path(__file__).parent.parent
    expected = {"enabled": False, "restart_max": 3, "restart_window_s": 60}
    for name, default in expected.items():
        path = root / f"ddflow/templates/upgrade/unreleased/knob_added.daemon.{name}.toml"
        changes = tomllib.loads(path.read_text())["change"]
        assert len(changes) == 1
        change = changes[0]
        actual = json.loads(change["new"])
        assert type(actual) is type(default) and actual == default
        assert change["key"] == f"daemon.{name}"
        assert change["impact"] == "additive"
        assert change["effect"].startswith("No process launch occurs;")
