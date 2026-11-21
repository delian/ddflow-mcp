"""A recorded worktree directory with no `.git` is not measured as the parent repo
(B9954673d0e).

`git -C <dir>` walks UP when `<dir>` holds no `.git`, so the primary checkout's own
uncommitted files (and HEAD) were reported as that item's dirty work: 'INSPECT FIRST'
over a tree that is not a worktree at all. Such a directory reports 'not a worktree (no
.git): nothing measured, leave it', is never swept, and never carries the parent's state.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import leases as L


def _seed(repo: Path, item: str) -> EventLog:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", item, {"parent": "P1", "title": item, "globs": [f"src/{item}/*"]})
    return log


def _no_git_orphan(repo: Path, item: str) -> Path:
    """An orphan whose directory lost its `.git` while the PRIMARY has uncommitted files."""
    out = LC.claim(repo, item, agent="crashed")
    assert out.exit == 0, out.reason
    wt = Path(out.data["worktree"])
    assert LC.release(repo, item, agent="crashed").exit == 0
    (wt / ".git").unlink()
    for n in range(3):
        (repo / f"primary_scratch_{n}.txt").write_text("the primary's own uncommitted file\n")
    return wt


def _rec(repo: Path, item: str, **kw):
    recs = L.scan(EventLog(repo, "scanner"), Config.load(repo), repo, **kw)
    return next(r for r in recs if r.item == item)


def test_no_git_dir_is_not_measured_as_the_parent_repo(repo):
    _seed(repo, "T1")
    _no_git_orphan(repo, "T1")
    rec = _rec(repo, "T1")
    assert rec.dirty_files == 0, f"the primary's files leaked in: {rec.dirty_files}"
    assert "INSPECT FIRST" not in rec.advice, rec.advice
    assert "not a worktree (no .git): nothing measured, leave it" in rec.advice, rec.advice
    # Unknown, never clean: nothing sweeps a directory nobody measured.
    assert rec.salvageable is None


def test_no_git_dir_is_not_measured_in_the_read_only_view_either(repo):
    _seed(repo, "T1")
    _no_git_orphan(repo, "T1")
    rec = _rec(repo, "T1", view=True)
    assert rec.dirty_files == 0 and "INSPECT FIRST" not in rec.advice, rec.advice
    assert "not a worktree (no .git)" in rec.advice, rec.advice
    assert not rec.budget_capped


def test_no_git_dir_past_the_view_cap_is_still_named(repo, monkeypatch):
    _seed(repo, "T1")
    _no_git_orphan(repo, "T1")
    cfg = Config.load(repo)
    monkeypatch.setattr(cfg.lease, "scan_view_trees_max", 0)
    rec = next(r for r in L.scan(EventLog(repo, "scanner"), cfg, repo, view=True) if r.item == "T1")
    assert "HEAD not resolved" not in rec.advice, rec.advice
    assert "not a worktree (no .git)" in rec.advice, rec.advice


def test_an_expired_lease_on_a_no_git_dir_is_never_swept(repo):
    """`sweep(apply=True)` expires only a measured tree (`salvageable is not None`)."""
    _seed(repo, "T1")
    out = LC.claim(repo, "T1", agent="crashed")
    wt = Path(out.data["worktree"])
    (wt / ".git").unlink()
    (repo / "primary_scratch.txt").write_text("the primary's own uncommitted file\n")
    rec = _rec(repo, "T1", now=time.time() + 10_000_000)
    assert rec.kind == "expired_lease", rec.kind
    assert rec.salvageable is None and rec.dirty_files == 0, rec
    assert "not a worktree (no .git)" in rec.advice, rec.advice


def test_a_dangling_git_symlink_is_not_a_worktree_either(repo):
    """git walks UP past a dangling `.git` symlink exactly as past a missing one."""
    _seed(repo, "T1")
    wt = _no_git_orphan(repo, "T1")
    (wt / ".git").symlink_to(repo / "no-such-gitdir")
    rec = _rec(repo, "T1")
    assert rec.dirty_files == 0 and "INSPECT FIRST" not in rec.advice, rec.advice
    assert "not a worktree (no .git)" in rec.advice, rec.advice


def test_a_git_file_naming_a_missing_gitdir_stays_unmeasurable(repo):
    _seed(repo, "T1")
    wt = _no_git_orphan(repo, "T1")
    (wt / ".git").write_text("gitdir: /nonexistent/broken\n")
    rec = _rec(repo, "T1")
    assert rec.salvageable is None and "COULD NOT MEASURE" in rec.advice, rec.advice


def test_a_real_worktree_with_a_git_entry_is_still_measured(repo):
    _seed(repo, "T2")
    out = LC.claim(repo, "T2", agent="crashed")
    wt = Path(out.data["worktree"])
    LC.release(repo, "T2", agent="crashed")
    (wt / "unshipped.py").write_text("# the only copy\n")
    rec = _rec(repo, "T2")
    assert rec.dirty_files == 1 and "INSPECT FIRST" in rec.advice, rec.advice
