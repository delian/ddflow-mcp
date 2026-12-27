"""An agent's environment cannot loosen a setting the config guard protects (B7307befedc).

`DDFLOW_<SECTION>_<KNOB>` is the last config layer. An agent that put one before its own command
granted itself standing approval, or emptied the forbidden-command list. For an agent such a value
is dropped and said; a person's shell, and every value that tightens, keep working.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import marked_ancestors_seam as seam
import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.services import identity as ID

ROOT = Path(__file__).resolve().parents[1]
RETRY = {"DDFLOW_APPROVALS_AUTO_APPROVE_AFTER_RETRIES": "1"}
MARKERS = ("CLAUDECODE", "DDFLOW_AGENT")


@pytest.fixture(autouse=True)
def _person(monkeypatch):
    """Nobody's marker unless the case sets one: the suite itself may run in an agent's shell."""
    for name in (*MARKERS, "DDFLOW_HOOKS_ALLOW", *RETRY):
        monkeypatch.delenv(name, raising=False)


def _run(repo, *argv, stdin="", **env):
    full = {**os.environ, "PYTHONPATH": seam.pythonpath(str(ROOT)), **env}
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), *argv],
        capture_output=True, text=True, cwd=repo, env=full, input=stdin, timeout=300,
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


@pytest.fixture
def proj(repo):
    assert run_cli(repo, "init")[0] == 0
    for item, more in (("T1", ()), ("T2", ("--needs", "T1"))):
        got = run_cli(repo, "task", "add", item, "--title", item, "--globs", f"{item}/*", *more)
        assert got[0] == 0, got
    return repo


# -- the reported route ----------------------------------------------------------------------


@pytest.mark.parametrize("who", ["CLAUDECODE", "DDFLOW_AGENT", "--agent"])
def test_an_agent_cannot_grant_itself_an_approval_through_the_environment(proj, who):
    env = {} if who == "--agent" else {who: "lane-a"}
    named = ("--agent", "lane-a") if who == "--agent" else ()
    for _try in range(3):  # a repeated refusal is what the retry rule answers
        code, out, err = _run(proj, *named, "claim", "T2", **env, **RETRY)
        assert code == 3, out + err
    events = [
        json.loads(line)
        for shard in (proj / ".ddflow" / "events").glob("*.jsonl")
        for line in shard.read_text().splitlines()
    ]
    assert not [e for e in events if e["kind"] == "lease.acquired"], events
    assert "DDFLOW_APPROVALS_AUTO_APPROVE_AFTER_RETRIES" in err and "ignored" in err


def test_an_agent_cannot_empty_the_forbidden_list_of_its_own_hook(proj):
    payload = {"cwd": str(proj), "tool_name": "Bash", "tool_input": {"command": "git push"}}
    env = {"CLAUDECODE": "1", "DDFLOW_HOOKS_FORBIDDEN_COMMANDS": "[]"}
    hook = ("hooks", "run", "pre_tool", "--harness", "claude")
    code, out, err = _run(proj, *hook, stdin=json.dumps(payload), **env)
    assert code == 0 and '"deny"' in out, out + err


# -- which values are dropped ----------------------------------------------------------------

LOOSENING = {
    "approvals.auto_approve_after_retries": "1",
    "approvals.policy": "claim_unavailable",
    "approvals.standing_window_s": "7200",
    "hooks.forbidden_commands": "[]",
    "hooks.allowed_commands": "git push",
    "premerge.enabled": "false",
    "enforce.commit_without_lease": "off",
    "review.max_rounds": "1",
    "review.on_exceed": "warn",
    "gates.task_pipeline": "research",
}
FREE = {
    "hooks.allowed_commands": "[]",
    "enforce.commit_without_lease": "block",
    "review.converge_floor": "HIGH",
    "ci.tests_scope": "full",
    "lease.ttl_s": "77",
}


def _var(key):
    return "DDFLOW_" + key.replace(".", "_").upper()


def _held(cfg, key):
    section, _, knob = key.partition(".")
    return getattr(getattr(cfg, section), knob)


@pytest.mark.parametrize("key", LOOSENING)
def test_a_loosening_value_is_dropped_for_an_agent_and_kept_for_a_person(tmp_path, key):
    base = Config.load(tmp_path, env={})
    env = {_var(key): LOOSENING[key]}
    person = Config.load(tmp_path, env=env)
    assert _held(person, key) != _held(base, key) and person.sources[key] == "env"
    agent = Config.load(tmp_path, env={**env, "DDFLOW_AGENT": "lane-a"})
    assert _held(agent, key) == _held(base, key) and agent.sources[key] == base.sources[key]


@pytest.mark.parametrize("key", FREE)
def test_a_value_that_loosens_nothing_works_for_an_agent(tmp_path, key):
    env = {_var(key): FREE[key], "DDFLOW_AGENT": "lane-a"}
    assert Config.load(tmp_path, env=env).sources[key] == "env"


def test_a_value_the_project_set_stands_against_the_environment(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("[approvals]\nstanding_window_s = 60\n")
    env = {"DDFLOW_APPROVALS_STANDING_WINDOW_S": "7200", "DDFLOW_AGENT": "lane-a"}
    cfg = Config.load(tmp_path, env=env)
    assert (cfg.approvals.standing_window_s, cfg.sources["approvals.standing_window_s"]) == (
        60,
        "file",
    )


def test_one_dropped_value_leaves_the_others(tmp_path):
    env = {"DDFLOW_AGENT": "lane-a", "DDFLOW_LEASE_TTL_S": "77", "DDFLOW_HOOKS_FORBIDDEN_COMMANDS": "[]"}  # fmt: skip
    cfg = Config.load(tmp_path, env=env)
    assert cfg.lease.ttl_s == 77 and cfg.hooks.forbidden_commands


def test_a_call_over_mcp_is_an_agents(tmp_path, monkeypatch):
    monkeypatch.setenv(_var("approvals.policy"), "claim_unavailable")
    base = Config.load(tmp_path, env={}).approvals.policy
    assert Config.load(tmp_path).approvals.policy == ["claim_unavailable"]  # a person's shell
    with ID.via_mcp():
        assert Config.load(tmp_path).approvals.policy == base


# -- a person's shell ------------------------------------------------------------------------


def test_a_person_still_overrides_a_setting_for_one_command(proj):
    code, out, err = _run(proj, "config", "--explain", **RETRY)
    assert code == 0 and "is ignored" not in err, out + err
    assert re.search(r"approvals.auto_approve_after_retries = 1 +\[env\]", out), out[:2000]
