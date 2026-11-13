"""GM-auto-sync-main / B1c1e1c9213: a lane behind its base is brought up to date once, before its
ci / unit_tests gates; a conflict is reported and never resolved; the primary checkout is never
touched; the baseline of a branch that did not take main in is the part of main it contains."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle.sync import auto_sync
from ddflow.config import Config
from ddflow.infra import worktree as W
from ddflow.services import autosync as AS

ME = "agent-autosync"
ID = "tests/test_x.py::test_a"


def _git(cwd, *a):
    return subprocess.run(
        ["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True
    ).stdout.strip()


def _land(repo: Path, name: str, text: str = "x\n") -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"main: {name}")


def _claimed(repo: Path) -> Path:
    from helpers import items_of

    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    out = A.claim(repo, "T1", agent=ME)
    assert out.ok, out.reason
    return W.load_path(repo, items_of(repo)["T1"].worktree)


def _set(repo: Path, key: str, value: str) -> None:
    code, _o, err = run_cli(repo, "config", "--set", key, value)
    assert code == 0, err


# -- the policy -----------------------------------------------------------------------


def test_a_lane_behind_main_is_synced_once(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "merged", out
    assert (wt / "src" / "a.py").exists()
    again = auto_sync(repo, "T1", "gate", agent=ME)
    assert again is not None and again.data["status"] == "current"


def test_a_conflict_is_reported_never_resolved(repo):
    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "c.py").write_text("branch\n")
    _git(wt, "add", "src/c.py")
    _git(wt, "commit", "-qm", "branch c")
    head = _git(wt, "rev-parse", "HEAD")
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "conflict"
    assert "src/c.py" in out.data["conflicts"]
    assert _git(wt, "rev-parse", "HEAD") == head and _git(wt, "status", "--porcelain") == ""


def test_the_knob_off_leaves_the_lane_behind(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    _set(repo, "worktree.auto_sync", "false")
    assert auto_sync(repo, "T1", "gate", agent=ME) is None
    assert not (wt / "src" / "a.py").exists()


@pytest.mark.parametrize(("when", "asked", "runs"), [
    ("claim", "gate", False), ("gate", "gate", True), ("both", "claim", True), ("gate", "claim", False),
])  # fmt: skip
def test_when_picks_the_moment(repo, when, asked, runs):
    _claimed(repo)
    _land(repo, "src/a.py")
    _set(repo, "worktree.auto_sync_when", when)
    assert (auto_sync(repo, "T1", asked, agent=ME) is not None) is runs


def test_the_primary_checkout_is_never_synced(repo):
    assert AS.is_primary(repo, repo)
    assert not AS.usable(repo, repo)
    assert not AS.usable(repo, None)


def test_a_reclaim_of_a_lagging_lane_syncs_it_and_tells_a_conflict(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    _land(repo, "src/c.py", "main\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "c.py").write_text("branch\n")
    _git(wt, "add", "src/c.py")
    _git(wt, "commit", "-qm", "branch c")
    out = A.claim(repo, "T1", agent=ME)
    assert out.ok, out.reason
    assert "auto-sync" in out.data["sync_warn"] and "src/c.py" in out.data["sync_warn"]
    assert not (wt / "src" / "a.py").exists()  # the conflict left the lane as it was


def test_a_path_inside_the_primary_is_not_a_tree_of_its_own(repo):
    _claimed(repo)
    assert not AS.usable(repo, repo / "src")
    assert AS.usable(repo, W.load_path(repo, ".ddflow/worktrees/T1"))


def test_a_failed_abort_stops_the_gate_whatever_the_knobs_say(repo):
    cfg = Config()
    cfg.worktree.auto_sync_refuse_on_conflict = False
    assert AS.blocks(cfg, "conflict", aborted=False)
    assert not AS.blocks(cfg, "conflict", aborted=True)
    cfg.worktree.auto_sync_refuse_on_conflict = True
    assert AS.blocks(cfg, "conflict") and not AS.blocks(cfg, "refused")


def test_a_dirty_tree_is_refused_untouched(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("dirty\n")
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "refused"
    assert (wt / "README.md").read_text() == "dirty\n" and not (wt / "src" / "a.py").exists()


def test_merge_never_rewrites_history_and_rebase_only_when_chosen(repo):
    wt = _claimed(repo)
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "mine.py").write_text("m\n")
    _git(wt, "add", "src/mine.py")
    _git(wt, "commit", "-qm", "mine")
    mine = _git(wt, "rev-parse", "HEAD")
    _land(repo, "src/a.py")
    assert Config.load(repo).worktree.auto_sync_strategy == "merge"
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "merged"
    assert _git(wt, "merge-base", "--is-ancestor", mine, "HEAD") == ""  # the old commit is kept


def test_a_chosen_rebase_replays_the_branch_and_aborts_on_conflict(repo):
    wt = _claimed(repo)
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "mine.py").write_text("m\n")
    _git(wt, "add", "src/mine.py")
    _git(wt, "commit", "-qm", "mine")
    _land(repo, "src/a.py")
    _set(repo, "worktree.auto_sync_strategy", "rebase")
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "rebased", out
    assert _git(wt, "rev-list", "--merges", "--count", "HEAD") == "0"
    assert (wt / "src" / "a.py").exists() and (wt / "src" / "mine.py").exists()
    # a conflicting rebase is aborted and the branch left as it was
    _land(repo, "src/k.py", "main\n")
    (wt / "src" / "k.py").write_text("branch\n")
    _git(wt, "add", "src/k.py")
    _git(wt, "commit", "-qm", "branch k")
    head = _git(wt, "rev-parse", "HEAD")
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert (
        out is not None and out.data["status"] == "conflict" and "src/k.py" in out.data["conflicts"]
    )
    assert _git(wt, "rev-parse", "HEAD") == head and _git(wt, "status", "--porcelain") == ""


def test_a_rebase_already_in_progress_is_never_aborted_and_a_refusal_aborts_nothing(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    _set(repo, "worktree.auto_sync_strategy", "rebase")
    assert (wt / ".git").is_file()  # a linked worktree, not the primary
    gitdir = Path(_git(wt, "rev-parse", "--git-dir"))
    gitdir = gitdir if gitdir.is_absolute() else wt / gitdir
    (gitdir / "rebase-merge").mkdir()
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "refused" and "rebase" in out.data["detail"]
    assert (gitdir / "rebase-merge").exists()  # the user's rebase is theirs: not touched
    (gitdir / "rebase-merge").rmdir()
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "a.py").write_text("mine\n")  # untracked: the rebase is refused before it starts
    out = auto_sync(repo, "T1", "gate", agent=ME)
    assert out is not None and out.data["status"] == "refused"
    assert out.data["aborted"] is True and "mid-rebase" not in out.data["detail"]


# -- the four ways to configure --------------------------------------------------------


def test_the_knobs_are_set_over_the_cli_and_over_mcp(repo):
    from ddflow.surfaces.mcp import Server

    run_cli(repo, "init")
    _set(repo, "worktree.auto_sync_strategy", "rebase")
    assert Config.load(repo).worktree.auto_sync_strategy == "rebase"
    msg = {"name": "ddflow_configure", "arguments": {"set": "worktree.auto_sync", "value": "false"}}
    got = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": msg})
    assert not got["result"].get("isError"), got
    assert Config.load(repo).worktree.auto_sync is False
    code, _o, _e = run_cli(repo, "config", "--set", "worktree.auto_sync_when", "sometimes")
    assert code != 0  # a value outside the choices is refused


def test_the_help_topic_gives_a_prompt_example():
    text = (
        Path(__file__).resolve().parents[1] / "ddflow/templates/prompts/help/parallel.md"
    ).read_text("utf-8")
    assert "worktree.auto_sync" in text


# -- the gate -------------------------------------------------------------------------


def _gate_project(repo: Path) -> Path:
    wt = _claimed(repo)
    (repo / ".ddflow" / "gates.toml").write_text('[gate.unit_tests]\ncommand = "true"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "gates")
    return wt


def test_a_gate_run_brings_a_lagging_lane_up_first(repo):
    wt = _gate_project(repo)
    _land(repo, "src/a.py")
    assert not (wt / "src" / "a.py").exists()
    run_cli(repo, "gate", "run", "T1", "unit_tests", agent=ME)
    assert (wt / "src" / "a.py").exists()


def test_a_conflict_stops_the_gate_unless_told_otherwise(repo):
    wt = _gate_project(repo)
    _land(repo, "src/c.py", "main\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src" / "c.py").write_text("branch\n")
    _git(wt, "add", "src/c.py")
    _git(wt, "commit", "-qm", "branch c")
    code, out, err = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent=ME)
    assert code == 3, (out, err)
    assert "auto-sync" in out and "src/c.py" in out
    _set(repo, "worktree.auto_sync_refuse_on_conflict", "false")
    code, out, err = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent=ME)
    assert code != 3, (out, err)


# -- B1c1e1c9213: the baseline is the part of the base the branch contains -----------------


def _fake_pytest_project(repo: Path) -> None:
    run_cli(repo, "init")
    (repo / "healthy").write_text("")
    (repo / "bin").mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_a():\n    pass\n")
    script = repo / "bin" / "pytest"
    script.write_text(
        "#!/bin/sh\n"
        'if [ -e "$(dirname "$0")/../healthy" ]; then echo "1 passed in 0.1s"; exit 0; fi\n'
        "printf '____ test_a ____\\nE assert 1 == 2\\n=== short test summary info ===\\n"
        f"FAILED {ID} - assert 1 == 2\\n1 failed in 0.1s\\n'; exit 1\n"
    )
    script.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")


def _apply(repo: Path, tree: Path):
    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    cfg = Config()
    cfg.gates.baseline_cache_ttl_s = 0
    ev: dict = {"failed_tests": [ID]}
    gdef = GateDef(id="unit_tests", command="./bin/pytest -q tests/")

    def run(g, where=None):
        got = subprocess.run(["sh", "-c", g.command], cwd=where, capture_output=True, text=True)
        failed = got.returncode != 0
        return (
            "failed" if failed else "passed",
            {
                "exit": got.returncode,
                "summary": [f"1 {'failed' if failed else 'passed'} in 0.1s"],
                "tail": got.stdout,
                "failed_tests": [ID] if failed else [],
            },
        )

    it = SimpleNamespace(id="T1", base="main")
    got = GB.apply(repo, cfg, ME, it, "unit_tests", gdef, "failed", ev, run, False, cwd=tree)
    return got, ev


def _lagging_branch(repo: Path) -> tuple[Path, str]:
    """The branch breaks test_a; main breaks it too, later; the branch does not take main in."""
    _fake_pytest_project(repo)
    fork = _git(repo, "rev-parse", "HEAD")
    tree = repo.parent / "lag-tree"
    _git(repo, "worktree", "add", "-q", "-b", "lag", str(tree), fork)
    (tree / "healthy").unlink()
    _git(tree, "commit", "-qam", "branch breaks test_a")
    (repo / "healthy").unlink()
    _git(repo, "commit", "-qam", "main breaks test_a later")
    return tree, fork


def test_a_lagging_branch_is_not_baseline_red_for_what_main_broke_after_its_fork(repo):
    tree, fork = _lagging_branch(repo)
    (outcome, why), ev = _apply(repo, tree)
    assert outcome == "failed", why  # the fork was healthy: the branch's own fault
    assert ev["baseline"]["base_sha"] == fork and ev["baseline"]["base"] == "main"


def test_a_lane_without_commits_of_its_own_is_measured_at_its_fork_too(repo):
    _fake_pytest_project(repo)
    fork = _git(repo, "rev-parse", "HEAD")
    tree = repo.parent / "lag-tree"
    _git(repo, "worktree", "add", "-q", "-b", "lag", str(tree), fork)
    (tree / "healthy").unlink()  # uncommitted: HEAD is still the fork, an ancestor of main
    (repo / "healthy").unlink()
    _git(repo, "commit", "-qam", "main breaks test_a later")
    (outcome, why), ev = _apply(repo, tree)
    assert outcome == "failed", why
    assert ev["baseline"]["base_sha"] == fork


def test_a_detached_checkout_of_merged_work_is_measured_at_the_tip(repo):
    _fake_pytest_project(repo)
    old = _git(repo, "rev-parse", "HEAD")
    _land(repo, "later.txt")
    tree = repo.parent / "detached"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree), old)
    assert AS.fork_point(repo, tree, "main") == ""


def test_a_branch_that_took_main_in_is_measured_at_main(repo):
    tree, _fork = _lagging_branch(repo)
    _git(tree, "merge", "-q", "--no-edit", "main")
    (outcome, _why), ev = _apply(repo, tree)
    assert outcome == "partial"  # main is red too, and the branch holds all of it
    assert ev["baseline"]["base_sha"] == _git(repo, "rev-parse", "main")


def test_a_tree_holding_nothing_the_base_lacks_is_measured_at_the_tip(repo):
    _fake_pytest_project(repo)
    assert AS.fork_point(repo, repo, "main") == ""
    assert AS.fork_point(repo, repo, "nope") == ""
