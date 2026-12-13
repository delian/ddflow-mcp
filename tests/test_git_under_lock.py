"""No git subprocess runs while the events lock is held (Block-git-under-events-lock): every
other command waits for that lock, so a `git status` over a big tree made under it stalls
the whole queue. The doors are driven in process and every `git` started is recorded with
whether this thread held the lock."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api.items._add import phase_close
from ddflow.api.items._edit import ItemEdit, update
from ddflow.api.knowledge.bugs import bug_found
from ddflow.api.lifecycle.claim import claim
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import _HELD
from ddflow.services import eventcommit as EC

A = "agent-a"


def _held() -> bool:
    me = (os.getpid(), threading.get_ident())
    return any(key[:2] == me and depth > 0 for key, depth in list(_HELD.items()))


@pytest.fixture
def under_lock(monkeypatch):
    """The git commands started while this thread held the events lock."""
    seen: list[str] = []
    real = subprocess.Popen.__init__

    def init(self, args, *a, **k):
        argv = args if isinstance(args, (list, tuple)) else [args]
        if Path(str(argv[0])).name == "git" and _held():
            where = [f"{Path(f.filename).name}:{f.name}" for f in traceback.extract_stack()[-9:-1]]
            seen.append(f"git {' '.join(map(str, argv[1:]))} <- {' < '.join(where[::-1])}")
        real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return seen


def _git(repo: Path, *argv: str) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True
    )
    return p.stdout.strip()


def _init(repo: Path) -> None:
    assert run_cli(repo, "init", agent=A)[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")


def _commit(repo: Path, path: str, message: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(message + "\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _task(repo: Path, item: str, *extra: str) -> None:
    code, out, err = run_cli(repo, "task", "add", item, "--title", item, *extra, agent=A)
    assert code == 0, out + err


def test_a_claim_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    got = claim(repo, "T1", no_worktree=True, agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []
    assert EventLog(repo, A).clone_id(create=False)  # the claim still records its clone


def test_an_event_commit_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    log = EventLog(repo, A)
    cfg = Config.load(repo)
    got = EC.commit_at(log, cfg, "stop", "stop")
    assert got.get("events_committed"), got
    assert under_lock == []
    assert EC.uncommitted_shards(repo) == []


def test_a_shard_rewritten_after_the_listing_is_listed_again(repo, monkeypatch):
    """The listing is made outside the lock; a compaction in between moves events into a
    file the listing never saw, so committing the rewritten shard alone would drop them."""
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    log = EventLog(repo, A)
    archive = log.shard.with_name("archived-000000.jsonl")
    real = EC.uncommitted_shards
    calls: list[int] = []

    def listing_then_compaction(root):
        listed = real(root)
        if not calls:
            moved = log.shard.read_bytes()
            archive.write_bytes(moved)
            log.shard.unlink()
            log.shard.write_bytes(b"")
        calls.append(1)
        return listed

    monkeypatch.setattr(EC, "uncommitted_shards", listing_then_compaction)
    sha, note = EC.commit_shards(repo, "stop", hold=log.transaction)
    assert sha, note
    assert len(calls) > 1
    rel = archive.relative_to(repo).as_posix()
    assert rel in _git(repo, "ls-tree", "-r", "--name-only", sha).splitlines()


@pytest.mark.parametrize("globs", ["", "src/a.py,src/missing.py"])
def test_filing_a_bug_runs_no_git_under_the_lock(repo, under_lock, monkeypatch, globs):
    monkeypatch.chdir(repo)
    _init(repo)
    _commit(repo, "src/a.py", "a")
    _task(repo, "T1", "--globs", "src/a.py")
    got = bug_found(repo, summary="src/a.py is wrong", item="T1", id="B1", globs=globs, agent=A)
    assert got.exit == 0, got.data
    assert got.data["fix_task_filed"]
    assert bool(got.data["glob_warnings"]) == bool(globs)
    assert under_lock == []


def test_recording_a_landing_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    got = update(repo, "T1", ItemEdit(landed=sha, landed_paths=["src/a.py"]), agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []


def test_a_rebind_runs_no_git_under_the_lock(repo, under_lock, monkeypatch, tmp_path):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    assert claim(repo, "T1", no_worktree=True, agent=A).exit == 0
    tree = tmp_path / "elsewhere"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    under_lock.clear()
    got = update(repo, "T1", ItemEdit(worktree=str(tree)), agent=A)
    assert got.exit == 0, got.data
    assert got.data["branch"] == "side"
    assert under_lock == []


def test_closing_a_worked_phase_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    assert run_cli(repo, "phase", "add", "P1", "--title", "P1", agent=A)[0] == 0
    _task(repo, "T1", "--phase", "P1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    assert update(repo, "T1", ItemEdit(landed=sha), agent=A).exit == 0
    EventLog(repo, A).append("item.completed", "T1", {"kind": "task", "sha": sha})
    under_lock.clear()
    got = phase_close(repo, "P1", dry_run=True, agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []
