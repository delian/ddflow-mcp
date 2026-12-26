"""B183a60f80a: `ddflow doctor` flags a stale or legacy MCP server and a missing entry script."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

from ddflow.api.reporting import mcpfresh as MF
from ddflow.mcpshim import stale as ST

ROOT = Path(__file__).resolve().parents[1]


def _registered(tmp_path, swap=True):
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "a.py").write_text("X = 1\n")
    ST.record(tmp_path, src, ST.scan(src), swap, ST.own_scan(src))
    return src


def test_a_running_shim_whose_source_changed_is_flagged(tmp_path):
    src = _registered(tmp_path)
    assert MF._stale_servers(tmp_path) == []
    (src / "a.py").write_text("X = 22\n")
    [rec] = MF._stale_servers(tmp_path)
    assert rec["pid"] == os.getpid()
    [note] = [n for n in MF._doctor_notes(tmp_path) if "changed since" in n]
    assert "next request" in note


def test_a_shim_with_swap_off_is_told_to_reconnect(tmp_path):
    src = _registered(tmp_path, swap=False)
    (src / "a.py").write_text("X = 22\n")
    assert any("reconnect" in n and "swap is off" in n for n in MF._doctor_notes(tmp_path))


def test_a_dead_shims_record_is_ignored_and_forget_removes_ours(tmp_path):
    src = _registered(tmp_path)
    rec = tmp_path / ST.REGISTRY / f"{os.getpid()}.json"
    dead = rec.with_name("999999999.json")
    dead.write_text(json.dumps({**json.loads(rec.read_text()), "pid": 999999999}))
    (src / "a.py").write_text("X = 22\n")
    assert [r["pid"] for r in MF._stale_servers(tmp_path)] == [os.getpid()]
    ST.forget(tmp_path)
    assert not rec.exists() and MF._stale_servers(tmp_path) == []


def test_the_legacy_in_process_entry_is_flagged(tmp_path):
    cfg = {"mcpServers": {"ddflow": {"command": "python", "args": ["-m", "ddflow.surfaces.mcp"]}}}
    (tmp_path / ".mcp.json").write_text(json.dumps(cfg))
    assert MF._legacy_entries(tmp_path) == [".mcp.json"]
    cfg["mcpServers"]["ddflow"] = {
        "command": "python -m ddflow.surfaces.mcp"
    }  # whole launch string
    (tmp_path / ".mcp.json").write_text(json.dumps(cfg))
    assert MF._legacy_entries(tmp_path) == [".mcp.json"]
    cfg["mcpServers"]["ddflow"] = {"command": "python", "args": ["-m", "ddflow.mcpshim.shim"]}
    (tmp_path / ".mcp.json").write_text(json.dumps(cfg))
    assert MF._legacy_entries(tmp_path) == []


def test_the_entry_script_is_declared_and_its_target_exists():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    target = data["project"]["scripts"]["ddflow-mcp"]
    assert target == "ddflow.mcpshim.shim:main"
    from ddflow.mcpshim.shim import main

    assert callable(main)


def test_a_missing_entry_script_is_noted(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bin" / "python"))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert any("not installed" in n for n in MF._doctor_notes(tmp_path))
    (tmp_path / "bin").mkdir()
    script = tmp_path / "bin" / MF.SCRIPT
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    assert not any("not installed" in n for n in MF._doctor_notes(tmp_path))


def test_a_changed_shim_is_told_to_restart_even_when_its_worker_is_current(tmp_path):
    src = _registered(tmp_path)
    (src / "mcpshim").mkdir()
    (src / "mcpshim" / "shim.py").write_text("S = 1\n")
    ST.record(tmp_path, src, ST.scan(src), True, {})  # the worker is current, the shim is not
    [note] = [n for n in MF._doctor_notes(tmp_path) if "MCP shim" in n]
    assert "restart your agent" in note and str(os.getpid()) in note


def test_a_record_of_a_shim_older_than_this_check_asks_for_a_restart_only(tmp_path):
    src = _registered(tmp_path)
    rec = tmp_path / ST.REGISTRY / f"{os.getpid()}.json"
    data = json.loads(rec.read_text())
    del data["shim"]  # what 0.2.16 wrote: a stamp of times, not of content
    data["stamp"] = "0" * 12
    rec.write_text(json.dumps(data))
    assert MF._stale_servers(tmp_path) == [], "its stamp cannot be compared"
    [note] = [n for n in MF._doctor_notes(tmp_path) if "MCP s" in n]
    assert "restart your agent" in note
    assert src.is_dir()


def _target(shape):
    from ddflow.services import launchers as LA

    return next(t for t in LA.AGENT_TARGETS.values() if t.config and t.shape == shape)


def test_a_legacy_entry_in_a_toml_config_is_flagged(tmp_path):
    from ddflow.services.adopt import SHAPE_TOML

    rel = _target(SHAPE_TOML).config
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[mcp_servers.ddflow]\ncommand = "python"\nargs = ["-m", "ddflow.surfaces.mcp"]\n'
    )
    assert MF._legacy_entries(tmp_path) == [rel]
    path.write_text('[mcp_servers.ddflow]\ncommand = "ddflow-mcp"\n')
    assert MF._legacy_entries(tmp_path) == []
    path.write_text("[mcp_servers.ddflow\n")  # unreadable is reported elsewhere, never raised
    assert MF._legacy_entries(tmp_path) == []


def test_a_legacy_entry_in_the_cordis_overlay_is_flagged(tmp_path):
    from ddflow.services import mcpconfig as MC

    rel = _target(MC.SHAPE_CORDIS_PATCH).config
    row = MC.cordis_entry("ddflow", {"command": "python", "args": ["-m", "ddflow.surfaces.mcp"]})
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"- insert:\n    - {json.dumps(row)}  # ddflow-row:ddflow\n")
    assert MF._legacy_entries(tmp_path) == [rel]


def test_a_shim_that_could_not_restart_itself_says_why(tmp_path):
    src = _registered(tmp_path)
    (src / "mcpshim").mkdir()
    ST.record(tmp_path, src, ST.scan(src), True, {"mcpshim/x.py": (1, 1)}, "the new shim stopped")
    [note] = [n for n in MF._doctor_notes(tmp_path) if "MCP shim" in n]
    assert "could not restart itself: the new shim stopped" in note
