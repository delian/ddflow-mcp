"""Local standalone proof binds the source and actual landing target."""

from __future__ import annotations

from pathlib import Path

from helpers import git

from ddflow.api.lifecycle.merge import _land
from ddflow.config import Config
from ddflow.infra import worktree as W
from ddflow.services.red_proof import Proof


def _write_commit(tree: Path, name: str) -> str:
    (tree / name).write_text("fixture\n")
    git(tree, "add", "--", name)
    git(tree, "commit", "-qm", name)
    return git(tree, "rev-parse", "HEAD")


def test_local_landing_refuses_target_that_advances_after_proof_check(repo, monkeypatch):
    cfg = Config()
    wt = W.create(repo, cfg, "T1")
    proved = Proof(_write_commit(wt.path, "proved.py"), git(repo, "rev-parse", "HEAD"), "passed")
    merge = W.merge
    moved = ""

    def advance_target(*args, **kwargs):
        nonlocal moved
        moved = _write_commit(repo, "unproved.py")
        return merge(*args, **kwargs)

    monkeypatch.setattr(W, "merge", advance_target)

    result, refusal = _land(repo, cfg, wt, "T1", proved, "merge T1")

    assert moved
    assert git(repo, "rev-parse", "HEAD") == moved
    assert refusal is not None or not result.ok
    assert not (repo / "proved.py").exists()


def test_local_landing_never_follows_target_that_moves_at_git_merge(repo, monkeypatch):
    cfg = Config()
    wt = W.create(repo, cfg, "T1")
    other = W.create(repo, cfg, "T2")
    moved = _write_commit(other.path, "unproved.py")
    proved = Proof(_write_commit(wt.path, "proved.py"), git(repo, "rev-parse", "HEAD"), "passed")
    run_git = W.git
    advanced = False

    def advance_target(tree, *args, **kwargs):
        nonlocal advanced
        if Path(tree).resolve() == repo.resolve() and args[0] == "merge" and not advanced:
            advanced = True
            git(repo, "merge", "--ff-only", moved)
        return run_git(tree, *args, **kwargs)

    monkeypatch.setattr(W, "git", advance_target)

    result, refusal = _land(repo, cfg, wt, "T1", proved, "merge T1")

    assert advanced
    assert git(repo, "rev-parse", "HEAD") == moved
    assert refusal is not None or not result.ok


def test_local_landing_accepts_already_committed_log_changes_after_proof(repo):
    cfg = Config()
    wt = W.create(repo, cfg, "T1")
    proved = Proof(_write_commit(wt.path, "proved.py"), git(repo, "rev-parse", "HEAD"), "passed")
    (repo / ".ddflow/events").mkdir(parents=True, exist_ok=True)
    with_log = _write_commit(repo, ".ddflow/events/fixture.jsonl")

    result, refusal = _land(repo, cfg, wt, "T1", proved, "merge T1")

    assert refusal is None
    assert result.ok, result.err
    assert git(repo, "rev-parse", "HEAD^1") == with_log
    assert git(repo, "rev-parse", "HEAD^2") == proved.source_sha
