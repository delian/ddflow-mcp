"""Migration safety for customized recovery controls."""

from __future__ import annotations

from conftest import run_cli

from ddflow.config import Config
from ddflow.services import upgrade_manifest as UM
from ddflow.services import upgrade_plan_config as UP


def test_upgrade_preserves_explicit_recovery_kill_switch_and_attempt_cap(repo):
    """New recovery defaults must not undo explicit operator choices during upgrade."""
    assert run_cli(repo, "init")[0] == 0
    with (repo / ".ddflow" / "config.toml").open("a") as out:
        out.write("\n[recover]\nenabled = false\nmax_attempts = 5\n")
    cfg = Config.load(repo)

    items = UP.config_items(UM.changes_since("0"), cfg)
    overridden = {
        item["key"]: item
        for item in items
        if item["key"] == "recover" or item["key"].startswith("recover.")
    }

    assert overridden, "the recovery section produced no migration entries"
    assert "recover.auto" in overridden, "a known recovery knob was not evaluated"

    for item in overridden.values():
        assert item["action"] != UP.AGENT, item
    cfg = Config.load(repo).recover
    assert cfg.enabled is False
    assert cfg.max_attempts == 5
