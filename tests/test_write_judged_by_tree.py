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


def _run(repo, cwd, tool, args, *, sub="", named="", harness="claude"):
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
    return p


def _hook(repo, cwd, tool, args, **kw):
    p = _run(repo, cwd, tool, args, **kw)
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


def test_subagents_that_claim_at_once_keep_their_names(proj):
    """Each hook is a process of its own: none may write the file from what it read before."""
    from concurrent.futures import ThreadPoolExecutor

    from ddflow.services import hook_callers as HC

    def one(n):
        HC.learn(proj, f"sub-{n}", f"ddflow --agent lane-{n} claim L-1")

    with ThreadPoolExecutor(16) as pool:
        list(pool.map(one, range(40)))
    assert [HC.name_of(proj, f"sub-{n}") for n in range(40)] == [f"lane-{n}" for n in range(40)]


def test_a_name_just_renewed_is_the_last_to_be_forgotten(proj, monkeypatch):
    from ddflow.services import hook_callers as HC

    monkeypatch.setattr(HC, "_KEPT", 3)
    for n in (1, 2, 3):
        HC.learn(proj, f"sub-{n}", f"ddflow --agent lane-{n} claim L-1")
    HC.learn(proj, "sub-1", "ddflow --agent lane-1 heartbeat L-1")
    HC.learn(proj, "sub-4", "ddflow --agent lane-4 claim L-1")
    assert [bool(HC.name_of(proj, f"sub-{n}")) for n in (1, 2, 3, 4)] == [True, False, True, True]


def test_a_lapsed_lease_is_not_replaced_by_another_of_the_callers(proj):
    """Only a tree no lease speaks for may be its caller's own making."""
    assert run_cli(proj, "release", "L-2", agent=B)[0] == 0
    assert run_cli(proj, "task", "add", "N-1", "--title", "n", "--globs", "n/*")[0] == 0
    assert run_cli(proj, "claim", "N-1", "--no-worktree", agent=B)[0] == 0
    _lapse(proj, "L-1")
    why = _write(proj, _tree(proj, "L-1") / "n" / "a.py", named=B)[0]
    assert "L-1" in why, why
    own = _tree(proj, "made-by-hand")  # no lease ever named it
    own.mkdir()
    assert _write(proj, own / "n" / "x.py", cwd=own, named=B)[0] == ""


def _lapse(repo, item):
    from ddflow.core import leasesnap

    path = leasesnap.path_of(repo)
    data = json.loads(path.read_text())
    data["data"]["leases"][item]["renewed_at"] = 1.0
    path.write_text(json.dumps(data))


def test_a_holder_without_a_typed_name_is_known_wherever_it_stands(proj):
    """It claimed under the name derived from its folder; an unclaimed tree does not make it
    nobody."""
    assert run_cli(proj, "task", "add", "D-1", "--title", "d", "--globs", "D-1/*")[0] == 0
    assert run_cli(proj, "claim", "D-1")[0] == 0
    stale = _tree(proj, "stale")
    stale.mkdir()
    assert _write(proj, _tree(proj, "D-1") / "D-1" / "a.py", cwd=stale)[0] == ""
    assert "no live lease" not in _write(proj, _tree(proj, "D-1") / "D-1" / "a.py", cwd=stale)[1]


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


# -- outside the project ----------------------------------------------------------------------


@pytest.mark.parametrize("stands", ["primary", "tree"])
@pytest.mark.parametrize("sub", ["", "sub-1"])
def test_a_file_outside_the_project_is_no_leases_business(proj, tmp_path, stands, sub):
    """Operator, Qc3ea33ae02: "Only check files inside the project". Scratch files and an agent's own
    notes are its harness's to allow; no lease covers them."""
    if sub:
        _says(proj, sub, f"ddflow --agent {A} claim L-1")
    cwd = proj if stands == "primary" else _tree(proj, "L-1")
    for path in (tmp_path / "scratch" / "x.txt", proj.parent / "proj-notes" / "x.md"):
        assert _write(proj, path, cwd=cwd, sub=sub)[0] == "", path


@pytest.mark.parametrize("harness", ["claude", "qwen", "grok"])
def test_a_lane_named_by_its_launcher_is_still_held_to_its_worktree(proj, tmp_path, harness):
    """The operator was told that launched lanes stay as strict. Some agents have no check of the
    lane's own (`swarm.lanehooks.strength` says `detect`): for them this is the only one."""
    tree = _tree(proj, "L-1")
    outside = {"file_path": str(tmp_path / "x.txt"), "content": "x"}
    p = _run(proj, tree, "Write", outside, named=A, harness=harness)
    assert "outside the lane worktree" in p.stdout + p.stderr, (harness, p.stdout, p.stderr)


def test_a_link_into_the_project_is_inside_it(proj, tmp_path):
    (tmp_path / "link").symlink_to(proj)
    for named in ("", A):
        assert _write(proj, tmp_path / "link" / "src.py", named=named)[0] != "", named
        dots = f"{tmp_path}/scratch/../link/src.py"
        assert _write(proj, dots, named=named)[0] != "", named


def test_a_call_that_also_writes_inside_is_judged_for_that(proj, tmp_path):
    from ddflow.services.swarm import lanehooks_check as CK

    both = [str(tmp_path / "x.txt"), str(proj / "src.py")]
    code, why = CK.verdict(proj, A, both, _tree(proj, "L-1"), proj, project_only=True)
    assert code == CK.REFUSE and "src.py" in why and "x.txt" not in why, why


def test_a_launched_lanes_own_door_stays_as_strict(proj, tmp_path):
    """A headless lane is held to its worktree by its plugin, which asks for no such exception."""
    from ddflow.services.swarm import lanehooks_check as CK

    tree = _tree(proj, "L-1")
    code, why = CK.verdict(proj, A, [str(tmp_path / "x.txt")], tree, tree)
    assert code == CK.REFUSE and "outside the lane worktree" in why, why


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
            snap.write_text(
                '{"schema": 99, "data": {"leases": {}}}'
            )  # a torn one is rebuilt; a newer one is left
    why, note = _write(proj, _tree(proj, "L-1") / "other.py")
    assert why == "" and "not checked" in note, note
