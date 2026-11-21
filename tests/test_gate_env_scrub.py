"""A gate or CI command does not inherit the caller's identity (B3a8e04ca38).

A shell with `DDFLOW_AGENT` exported ran the project's test command with it, and three
`test_clone_id_recovery` tests that read the caller's identity failed in the gate while
passing without it. `[gates].scrub_env` removes the identity variables from the child's
environment, `[gates].keep_env` / `[ci].keep_env` preserve some.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import gateenv
from ddflow.services import gates as G
from ddflow.services.gateenv import _without_active_venv, child_env

SHOW = 'printf "[%s|%s|%s]" "${DDFLOW_AGENT-unset}" "${DDFLOW_SESSION_ID-unset}" "${KEEPME-unset}"'

SHOW_VENV = 'printf "[%s|%s]" "${VIRTUAL_ENV-unset}" "${VIRTUAL_ENV_PROMPT-unset}"'


def _gate(tmp_path, monkeypatch, cfg=None, **env):
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    monkeypatch.setenv("DDFLOW_SESSION_ID", "s1")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=SHOW), tmp_path, cfg=cfg)
    assert outcome == "passed", ev
    return ev["tail"]


def test_a_gate_command_does_not_see_the_callers_identity(tmp_path, monkeypatch):
    assert "[unset|unset|unset]" in _gate(tmp_path, monkeypatch)


def test_a_gate_command_does_not_see_the_callers_active_venv(tmp_path, monkeypatch):
    """B682472298e: a shell that activates a venv (the primary checkout's `.venv`, which
    every fleet agent's shell does) hands `VIRTUAL_ENV` to the gate command; a `uv run
    --active` / `pip install -e .` inside a worktree then repoints the shared `.venv`'s
    editable install at the worktree, and the next `ddflow` imports another lane's code."""
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / ".venv"))
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(primary)")
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=SHOW_VENV), tmp_path)
    assert outcome == "passed", ev
    assert "[unset|unset]" in ev["tail"], ev["tail"]


def test_the_active_venv_scrub_is_case_insensitive_on_a_case_blind_platform(monkeypatch):
    """A Windows environment is case-insensitive and can hand the pin back with any casing;
    there the active-venv variables are matched case-blind so no lowercase variant survives."""
    monkeypatch.setattr(gateenv, "CASE_BLIND_ENV", True)
    out = _without_active_venv(
        {"virtual_env": "/primary/.venv", "Virtual_Env_Prompt": "(primary)", "KEEP": "1"}
    )
    assert out == {"KEEP": "1"}


def test_a_differently_cased_variable_is_data_on_a_case_sensitive_platform(monkeypatch):
    """On POSIX `virtual_env` is not `VIRTUAL_ENV`, nothing reads it, and a caller's own
    variable of that name must reach the gate command untouched."""
    monkeypatch.setattr(gateenv, "CASE_BLIND_ENV", False)
    env = {"virtual_env": "/srv/config", "VIRTUAL_ENV": "/primary/.venv", "KEEP": "1"}
    assert _without_active_venv(env) == {"virtual_env": "/srv/config", "KEEP": "1"}


def test_path_is_left_alone_so_a_bare_python_still_resolves(tmp_path):
    """The activated venv's bin dir is often the only place `python` resolves on a host (no
    system `python`): stripping it left the gate suite's own `python -c ...` commands unable
    to run (9 failures in test_gate_suite_lock / test_gate_command_layer). Only the
    variables go; PATH is byte-for-byte what the caller had."""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    py = venv_bin / "python"
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    path = str(venv_bin) + os.pathsep + "/usr/bin"
    out = child_env(Config(), {"VIRTUAL_ENV": str(tmp_path / "venv"), "PATH": path})
    assert out == {"PATH": path}
    assert shutil.which("python", path=out["PATH"]) == str(py)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_a_gate_child_started_in_a_worktree_targets_the_worktrees_own_venv(tmp_path):
    """The ORIGINAL symptom (B682472298e), observed with uv itself: with the primary's venv
    active, uv run in a worktree that has its own `.venv` (`W.isolate_venv` gives it one)
    resolves the PRIMARY's environment, which is what lets `uv pip install -e .` repoint
    the shared editable install; through `child_env` it resolves the worktree's own."""
    uv = shutil.which("uv")
    primary, wt = tmp_path / "primary" / ".venv", tmp_path / "wt"
    wt.mkdir()
    for venv in (primary, wt / ".venv"):
        made = subprocess.run(
            [uv, "venv", "--quiet", "--python", sys.executable, str(venv)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert made.returncode == 0, made.stderr
    ambient = {**os.environ, "VIRTUAL_ENV": str(primary)}
    ambient.pop("VIRTUAL_ENV_PROMPT", None)

    def prefix(env: dict[str, str]) -> str:
        r = subprocess.run(
            [
                uv,
                "run",
                "--no-project",
                "--offline",
                "python",
                "-c",
                "import sys;print(sys.prefix)",
            ],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    assert Path(prefix(ambient)).resolve() == primary.resolve(), "symptom not reproduced"
    assert Path(prefix(child_env(Config(), ambient))).resolve() == (wt / ".venv").resolve()


def test_a_kept_active_venv_variable_is_still_scrubbed():
    """`keep_env` subtracts a kept name from the scrub set, never from the active-venv safety
    scrub: an explicitly kept `VIRTUAL_ENV` is still dropped, so a worktree's gate cannot
    repoint the shared editable install (B682472298e)."""
    cfg = Config()
    cfg.gates.keep_env = ["VIRTUAL_ENV"]
    out = child_env(cfg, {"VIRTUAL_ENV": "/primary/.venv", "VIRTUAL_ENV_PROMPT": "(primary)"})
    assert "VIRTUAL_ENV" not in out
    assert "VIRTUAL_ENV_PROMPT" not in out


def test_keep_env_preserves_a_scrubbed_variable(tmp_path, monkeypatch):
    cfg = Config()
    cfg.gates.keep_env = ["DDFLOW_AGENT"]
    assert "[someone|unset|unset]" in _gate(tmp_path, monkeypatch, cfg)


def test_scrub_env_removes_a_project_variable(tmp_path, monkeypatch):
    cfg = Config()
    cfg.gates.scrub_env = [*cfg.gates.scrub_env, "KEEPME"]
    assert "[unset|unset|unset]" in _gate(tmp_path, monkeypatch, cfg, KEEPME="x")
    assert "[unset|unset|x]" in _gate(tmp_path, monkeypatch, Config(), KEEPME="x")


def test_the_gates_own_env_still_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    gdef = G.GateDef(id="t", command=SHOW, env={"DDFLOW_AGENT": "chosen"})
    _, ev = G.run_command_gate(gdef, tmp_path)
    assert "[chosen|" in ev["tail"]


def test_the_ci_command_does_not_see_the_callers_identity(repo, monkeypatch):
    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    cfg = Config.load(repo)
    assert "[unset|" in CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail
    cfg.ci.keep_env = ["DDFLOW_AGENT"]
    assert "[someone|" in CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail


def test_child_env_leaves_everything_else(monkeypatch):
    assert child_env(None, {"A": "1", "DDFLOW_AGENT": "x"}) == {"A": "1"}


def test_a_machine_local_scrub_env_reaches_a_gate_run_in_the_items_worktree(repo, monkeypatch):
    """The local layer is git-ignored, so it is absent from the item's worktree: the gate
    must take the pipeline's resolved config, not re-read the worktree's."""
    import json

    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text(
        '[gates]\nscrub_env = ["DDFLOW_AGENT", "DDFLOW_SESSION_ID", "KEEPME"]\n'
    )
    (repo / ".ddflow" / "gates.toml").write_text(f"[gate.unit_tests]\ncommand = {SHOW!r}\n")
    monkeypatch.setenv("KEEPME", "x")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    code, out, err = run_cli(repo, "claim", "T1")
    assert code == 0, (out, err)
    code, out, err = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests")
    assert code == 0, (out, err)
    assert "[unset|unset|unset]" in json.loads(out)["evidence"]["tail"], out
