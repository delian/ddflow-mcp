"""Where the drift notice rides (DX-drift-notice): the heartbeat reply, the prompt hook's context,
and the knob that turns it off. The notice itself is `tests/test_drift_notice.py`."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.services import approval as APV

H = importlib.import_module("ddflow.api.setup.hooks")


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


# -- the prompt hook ----------------------------------------------------------------------------


def _prompt_stubs(monkeypatch, notice: str, hint: str = ""):
    monkeypatch.setattr(H.N, "for_hook", lambda *a, **k: hint)
    monkeypatch.setattr(H, "_prompt_core", lambda *a: SimpleNamespace(data={"result": "recorded"}))
    monkeypatch.setattr(
        H.DN, "for_tree", lambda repo, here, surface, **k: f"{notice}@{here}:{surface}"
    )


def test_the_prompt_hook_carries_the_drift_line_beside_the_dispatch_hint(tmp_path, monkeypatch):
    _prompt_stubs(monkeypatch, "main moved", hint="2 slots free")
    plan = SimpleNamespace(inject=("session_start", "prompt"))
    p = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="", cwd="/work/tree")
    res = H._on_prompt(tmp_path, "me", p, plan)
    assert res.context == "main moved@/work/tree:hook\n2 slots free"


def test_a_harness_that_names_no_tree_gets_no_drift_line_and_a_probe_computes_none(
    tmp_path, monkeypatch
):
    _prompt_stubs(monkeypatch, "main moved")
    plan = SimpleNamespace(inject=("prompt",))
    bare = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="", cwd="")
    assert H._on_prompt(tmp_path, "me", bare, plan).context == ""
    named = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="", cwd="/t")
    assert H._on_prompt(tmp_path, "me", named, plan, dry_run=True).context == ""


# -- the heartbeat reply ------------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _claimed(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "phase")
    run_cli(repo, "task", "add", "T", "--phase", "P", "--title", "task", "--globs", "mine/*.py")
    (repo / ".gitignore").write_text(".ddflow/local/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    code, out, err = run_cli(repo, "claim", "T")
    assert code == 0, (out, err)


def _base_moves(repo, rel: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(rel + "\n")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"base touches {rel}")


def test_the_heartbeat_says_the_base_moved_once_and_only_for_the_items_files(repo):
    _claimed(repo)
    _base_moves(repo, "elsewhere/x.py")  # not the item's files
    code, out, err = run_cli(repo, "--json", "heartbeat", "T")
    assert code == 0 and json.loads(out)["drift"] == "", (out, err)
    _base_moves(repo, "mine/a.py")
    code, text, err = run_cli(repo, "heartbeat", "T")
    assert code == 0 and "main moved:" in text and "touch" in text and "run ddflow sync" in text, (
        text,
        err,
    )
    code, again, _ = run_cli(repo, "heartbeat", "T")
    assert code == 0 and "main moved" not in again  # the same tip: once


def test_turned_off_the_heartbeat_stays_quiet(repo):
    _claimed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text('[sync]\nnotify = "off"\n')
    _base_moves(repo, "mine/a.py")
    code, out, _ = run_cli(repo, "--json", "heartbeat", "T")
    assert code == 0 and json.loads(out)["drift"] == ""


def test_gate_status_carries_the_line_once_as_a_note(repo):
    _claimed(repo)
    _base_moves(repo, "mine/a.py")
    code, text, err = run_cli(repo, "gate", "status", "T")
    assert code == 0 and "NOTE: main moved:" in text, (text, err)
    code, again, _ = run_cli(repo, "gate", "status", "T")
    assert code == 0 and "main moved" not in again


def test_the_real_prompt_hook_path_says_the_base_moved_for_the_tree_the_agent_works_in(
    repo, monkeypatch
):
    """Review finding (refuted by this): `for_tree` is called the way the handler calls it, with no
    stub: the line reaches the hook's context."""
    _claimed(repo)
    _base_moves(repo, "mine/a.py")
    wt = next((repo / ".ddflow" / "worktrees").iterdir())
    monkeypatch.setattr(H.N, "for_hook", lambda *a, **k: "")
    monkeypatch.setattr(H, "_prompt_core", lambda *a: SimpleNamespace(data={"result": "recorded"}))
    plan = SimpleNamespace(inject=("prompt",))
    p = SimpleNamespace(prompt="hi", session_id="", model="", raw={}, source="", cwd=str(wt))
    first = H._on_prompt(repo, "me", p, plan).context
    assert first.startswith("main moved:") and "run ddflow sync" in first
    assert H._on_prompt(repo, "me", p, plan).context == ""  # once
