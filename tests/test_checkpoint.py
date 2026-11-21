"""B189: `ddflow checkpoint` commits the event shards alone, mid-task; push is the operator's knob;
the brief names a leased item's branch that exists only on this machine."""

from __future__ import annotations

import json
import subprocess

from conftest import run_cli
from helpers import git as _git

from ddflow.services import eventcommit as EC


def _project(repo):
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")[0] == 0


def _remote(repo, tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "main")
    return bare


def _remote_head(bare, ref="main"):
    r = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "--verify", "--quiet", ref],
        capture_output=True,
        text=True,
    )
    return r.stdout.strip()


def test_checkpoint_commits_the_shards_mid_task_and_nothing_else(repo):
    _project(repo)
    assert run_cli(repo, "claim", "T1", "--no-worktree")[0] == 0
    (repo / "staged.txt").write_text("the operator's own work\n")
    _git(repo, "add", "staged.txt")
    assert EC.uncommitted_shards(repo)  # a claim is not a door: the shard waits
    code, out, err = run_cli(repo, "checkpoint")
    assert code == 0, out + err
    assert EC.uncommitted_shards(repo) == []
    assert _git(repo, "log", "-1", "--format=%s") == "events: checkpoint"
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert files and all(f.startswith(".ddflow/") for f in files), files
    assert "A  staged.txt" in _git(repo, "status", "--porcelain")


def test_checkpoint_with_nothing_to_commit_is_not_a_success(repo):
    _project(repo)
    run_cli(repo, "checkpoint")
    code, out, err = run_cli(repo, "checkpoint")
    assert code == 2, (code, out, err)  # nothing to do is not 0


def test_a_fresh_clone_after_checkpoint_folds_to_the_origin_state(repo, tmp_path):
    _project(repo)
    assert run_cli(repo, "claim", "T1", "--no-worktree")[0] == 0
    assert run_cli(repo, "checkpoint")[0] == 0
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)

    def state(root):
        code, out, err = run_cli(root, "--json", "show", "T1")
        assert code == 0, out + err
        d = json.loads(out)
        return d.get("state") or d.get("data", {}).get("state")

    assert state(clone) == state(repo) is not None


def test_push_is_off_by_default_and_the_commit_still_happens(repo, tmp_path):
    _project(repo)
    bare = _remote(repo, tmp_path)
    before = _remote_head(bare)
    assert run_cli(repo, "claim", "T1", "--no-worktree")[0] == 0
    code, out, err = run_cli(repo, "checkpoint", "--push")
    assert code == 0, out + err
    assert "not pushed" in out + err and "checkpoint_push" in out + err
    assert EC.uncommitted_shards(repo) == []
    assert _remote_head(bare) == before


def test_push_never_targets_main_without_its_own_knob(repo, tmp_path):
    _project(repo)
    bare = _remote(repo, tmp_path)
    before = _remote_head(bare)
    assert run_cli(repo, "config", "log.checkpoint_push", "true")[0] == 0
    _git(repo, "commit", "-qam", "config")
    run_cli(repo, "claim", "T1", "--no-worktree")
    _code, out, err = run_cli(repo, "checkpoint", "--push")
    assert "not pushed" in out + err and "checkpoint_push_main" in out + err
    assert _remote_head(bare) == before


def test_push_with_both_knobs_pushes_the_checkpoint(repo, tmp_path):
    _project(repo)
    bare = _remote(repo, tmp_path)
    assert run_cli(repo, "config", "log.checkpoint_push", "true")[0] == 0
    assert run_cli(repo, "config", "log.checkpoint_push_main", "true")[0] == 0
    _git(repo, "commit", "-qam", "config")
    run_cli(repo, "claim", "T1", "--no-worktree")
    code, out, err = run_cli(repo, "checkpoint", "--push")
    assert code == 0, out + err
    assert _remote_head(bare) == _git(repo, "rev-parse", "HEAD")


def test_brief_names_a_leased_branch_that_exists_only_here(repo, tmp_path):
    _project(repo)
    _remote(repo, tmp_path)
    assert run_cli(repo, "claim", "T1")[0] == 0
    wt = repo / ".ddflow" / "worktrees" / "T1"
    (wt / "a.py").write_text("x = 1\n")
    _git(wt, "add", "a.py")
    _git(wt, "commit", "-qm", "work")
    out = run_cli(repo, "brief")[1]
    assert "Unpushed work" in out and "ddflow/T1" in out
    _git(wt, "push", "-q", "origin", "ddflow/T1")
    assert "Unpushed work" not in run_cli(repo, "brief")[1]


def test_brief_is_silent_without_a_remote_or_commits(repo):
    _project(repo)
    assert run_cli(repo, "claim", "T1")[0] == 0
    assert "Unpushed work" not in run_cli(repo, "brief")[1]


def test_brief_is_silent_for_work_already_on_a_remote_branch_under_another_name(repo, tmp_path):
    _project(repo)
    bare = _remote(repo, tmp_path)
    assert run_cli(repo, "claim", "T1")[0] == 0
    wt = repo / ".ddflow" / "worktrees" / "T1"
    (wt / "a.py").write_text("x = 1\n")
    _git(wt, "add", "a.py")
    _git(wt, "commit", "-qm", "work")
    # the same commit reaches the remote as main, not as ddflow/T1
    _git(wt, "push", "-q", "origin", "HEAD:main")
    _git(repo, "fetch", "-q", "origin")
    assert "Unpushed work" not in run_cli(repo, "brief")[1], bare


def test_unpushed_history_of_the_base_is_not_the_items(repo, tmp_path):
    _project(repo)
    _remote(repo, tmp_path)
    (repo / "later.txt").write_text("main moved on, unpushed\n")
    _git(repo, "add", "later.txt")
    _git(repo, "commit", "-qm", "main only")
    assert run_cli(repo, "claim", "T1")[0] == 0
    assert "Unpushed work" not in run_cli(repo, "brief")[1]
