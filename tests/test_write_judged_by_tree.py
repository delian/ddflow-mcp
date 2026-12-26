"""A file write is judged by the worktree the FILE lies in, whoever's folder the hook runs in.

Claude runs a subagent's hooks in the folder of the session that started it, the primary checkout.
Judged by that folder, a lane's edit of its own tree was refused, and once the coordinator held any
lease every edit under `.ddflow/worktrees/` passed as ddflow's own bookkeeping (B1704d29093).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli
from test_pretool_refusal_holds import _denied

ROOT = Path(__file__).resolve().parents[1]
A, B = "lane-a", "lane-b"


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == 0
    for item, agent in (("L-1", A), ("L-2", B)):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", f"{item}/*")[0] == 0
        assert run_cli(repo, "claim", item, agent=agent)[0] == 0
    return repo


def _tree(repo, item):
    return repo / ".ddflow" / "worktrees" / item


def _hook(repo, cwd, tool, args, *, sub="", named="", harness="claude"):
    env = {k: v for k, v in os.environ.items() if k not in ("DDFLOW_AGENT", "DDFLOW_TOKEN")}
    env |= {"PYTHONPATH": str(ROOT), **({"DDFLOW_AGENT": named} if named else {})}
    payload = {"session_id": "s-1", "cwd": str(cwd), "tool_name": tool, "tool_input": args}
    if sub:
        payload |= {"agent_id": sub, "agent_type": "general-purpose"}
    words = ("--repo", str(repo), "hooks", "run", "pre_tool", "--harness", harness)
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", *words],
        capture_output=True, text=True, cwd=cwd, env=env, input=json.dumps(payload), timeout=300,
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    return _denied(p.stdout), p.stderr


def _write(repo, path, *, cwd=None, **kw):
    return _hook(repo, cwd or repo, "Write", {"file_path": str(path), "content": "x"}, **kw)


def _says(repo, sub, line):
    """The subagent ``sub`` runs a shell command (looked at, never executed)."""
    return _hook(repo, repo, "Bash", {"command": line}, sub=sub)


def _coordinator_holds_a_lease(repo):
    assert run_cli(repo, "task", "add", "C-1", "--title", "c", "--globs", "c/*")[0] == 0
    assert run_cli(repo, "claim", "C-1", "--no-worktree")[0] == 0


# -- from the primary, where a subagent's hooks run ------------------------------------------


@pytest.mark.parametrize("coordinator", [False, True], ids=["no-lease", "coordinator-holds-one"])
def test_an_edit_in_a_lanes_tree_is_judged_by_that_trees_lease(proj, coordinator):
    if coordinator:
        _coordinator_holds_a_lease(proj)
    assert _write(proj, _tree(proj, "L-1") / "L-1" / "a.py")[0] == ""
    why = _write(proj, _tree(proj, "L-1") / "other.py")[0]
    assert "other.py" in why and "L-1" in why, why


def test_the_callers_that_cannot_be_told_apart_are_said_to_be(proj):
    why, note = _write(proj, _tree(proj, "L-1") / "L-1" / "a.py")
    assert why == "" and "told apart" in note and A in note, note


def test_a_subagent_that_claimed_as_one_lane_may_not_write_in_anothers_tree(proj):
    _says(proj, "sub-1", f"cd {proj} && ddflow --agent {A} heartbeat L-1")
    _says(proj, "sub-2", f"ddflow --agent={B} claim L-2 --note x")
    own, note = _write(proj, _tree(proj, "L-1") / "L-1" / "a.py", sub="sub-1")
    assert own == "" and "told apart" not in note
    why = _write(proj, _tree(proj, "L-1") / "L-1" / "a.py", sub="sub-2")[0]
    assert A in why and B in why, why
    assert _write(proj, _tree(proj, "L-2") / "L-2" / "a.py", sub="sub-2")[0] == ""


def test_only_the_claiming_verbs_name_a_subagent(proj):
    """Looking at another lane, or writing its name in a message, is not being that lane."""
    _says(proj, "sub-1", f"ddflow --agent {A} claim L-1")
    for line in (
        f"ddflow --agent {B} show L-2",
        f"echo ddflow --agent {B} claim L-2",
        f"git commit -m 'ddflow --agent {B} heartbeat'",
    ):
        _says(proj, "sub-1", line)
    assert _write(proj, _tree(proj, "L-1") / "L-1" / "a.py", sub="sub-1")[0] == ""


def test_a_tree_nobody_holds_is_not_bookkeeping(proj):
    _coordinator_holds_a_lease(proj)
    assert run_cli(proj, "release", "L-1", agent=A)[0] == 0
    why = _write(proj, _tree(proj, "L-1") / "L-1" / "a.py")[0]
    assert "no live lease" in why and "L-1" in why, why


# -- a caller who gives its name -------------------------------------------------------------


@pytest.mark.parametrize("stands", ["primary", "own", "other"])
def test_a_named_lane_writes_its_own_tree_from_anywhere_and_no_other(proj, stands):
    cwd = {"primary": proj, "own": _tree(proj, "L-1"), "other": _tree(proj, "L-2")}[stands]
    ok = _write(proj, _tree(proj, "L-1") / "L-1" / "a.py", cwd=cwd, named=A)[0]
    assert ok == "", ok
    why = _write(proj, _tree(proj, "L-2") / "L-2" / "a.py", cwd=cwd, named=A)[0]
    assert B in why, why


def test_a_lane_in_its_own_tree_may_not_write_the_primarys_copy(proj):
    for named in (A, ""):
        why = _write(proj, proj / "L-1" / "a.py", cwd=_tree(proj, "L-1"), named=named)[0]
        assert "outside the lane worktree" in why, (named, why)


# -- this machine's own folder ---------------------------------------------------------------


@pytest.mark.parametrize("cwd", ["primary", "tree"])
@pytest.mark.parametrize("named", ["", A])
def test_local_notes_and_logs_are_free_for_everyone(proj, cwd, named):
    stands = proj if cwd == "primary" else _tree(proj, "L-1")
    path = proj / ".ddflow" / "local" / "notes" / "x.log"
    assert _write(proj, path, cwd=stands, named=named)[0] == ""


def test_the_config_files_in_it_are_not(proj):
    loose = {
        "file_path": str(proj / ".ddflow" / "local" / "config.toml"),
        "content": "[approvals]\nauto_approve_after_retries = 1\n",
    }
    why = _hook(proj, proj, "Write", loose)[0]
    assert "config guard" in why, why


def test_the_coordinators_own_work_in_the_primary_is_as_before(proj):
    assert "no live lease" in _write(proj, proj / "c" / "a.py")[0]
    _coordinator_holds_a_lease(proj)
    assert _write(proj, proj / "c" / "a.py")[0] == ""
    assert _write(proj, proj / "docs" / "ddflow" / "x.md")[0] == ""  # ddflow's own files
    assert "outside the item's lease globs" in _write(proj, proj / "other.py")[0]


def test_when_the_leases_cannot_be_read_the_call_is_allowed_and_that_is_said(proj):
    for snap in (proj / ".ddflow").rglob("*lease*snap*"):
        if snap.is_file():
            snap.write_text("{ torn")
    why, note = _write(proj, _tree(proj, "L-1") / "other.py")
    assert why == "" and "not checked" in note, note
