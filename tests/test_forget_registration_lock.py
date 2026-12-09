"""`forget_registration` cannot lose a `git worktree lock` that lands mid-removal (B7039e5dfa1).

It checked the registration's `locked` file and then removed the entry: a lock taken between
the two was deleted with it. The window is made deterministic by running the lock at the
moment the entry is removed. A lock must then either fail visibly or survive.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git_quiet as _git
from helpers import git_raw

from ddflow.infra import fsio
from ddflow.infra.worktree import _reserve as R


def test_a_lock_taken_while_the_registration_is_removed_is_not_lost(repo, monkeypatch):
    tree = repo.parent / "gone-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "gone-work")
    shutil.rmtree(tree)  # the directory is missing: its registration is what remains
    real, locked = fsio.rmtree_owned, []

    def lock_then_remove(path, **kw):
        locked.append(
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "lock", str(tree)], capture_output=True
            ).returncode
        )
        real(path, **kw)

    monkeypatch.setattr(R.fsio, "rmtree_owned", lock_then_remove)
    R.forget_registration(repo, tree)

    listed = git_raw(repo, "worktree", "list", "--porcelain")
    assert locked, "the entry was never removed"
    assert locked[0] != 0 or str(tree) in listed, "a successful lock vanished with its entry"


def test_a_failed_removal_leaves_the_entry_where_a_retry_finds_it(repo, monkeypatch):
    tree = repo.parent / "stuck-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "stuck-work")
    shutil.rmtree(tree)

    def refuse(path, **kw):
        raise PermissionError("denied")

    monkeypatch.setattr(R.fsio, "rmtree_owned", refuse)
    assert "could not be removed" in R.forget_registration(repo, tree)
    assert str(tree) in git_raw(repo, "worktree", "list", "--porcelain")


def test_a_registration_that_cannot_be_put_back_is_reported_where_it_is(repo, monkeypatch):
    tree = repo.parent / "stranded-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "stranded-work")
    shutil.rmtree(tree)
    real_rename = R.fsio.replace_path

    def refuse(path, **kw):
        raise PermissionError("denied")

    def no_way_back(src, dst):
        if Path(src).name.startswith("ddflow-forgetting-"):
            raise OSError("occupied")
        real_rename(src, dst)

    monkeypatch.setattr(R.fsio, "rmtree_owned", refuse)
    monkeypatch.setattr(R.fsio, "replace_path", no_way_back)
    why = R.forget_registration(repo, tree)
    assert "ddflow-forgetting-" in why and "put back" in why, why


def test_a_registration_held_by_a_peer_is_not_reported_dropped(repo):
    tree = repo.parent / "peer-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "peer-work")
    shutil.rmtree(tree)
    admin = next((repo / ".git" / "worktrees").iterdir())
    admin.rename(repo / ".git" / f"ddflow-forgetting-{admin.name}-1-2")  # a peer holds it
    assert R._drop_unlocked(repo / ".git", admin) != ""


def test_a_registration_a_peer_put_back_is_not_reported_dropped(repo, monkeypatch):
    tree = repo.parent / "restored-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "restored-work")
    shutil.rmtree(tree)
    admin = next((repo / ".git" / "worktrees").iterdir())
    real_rename = R.fsio.replace_path

    def lose_the_race(src, dst):
        if Path(src) == admin:
            raise FileNotFoundError(src)  # the peer held it a moment ago, and has restored it
        real_rename(src, dst)

    monkeypatch.setattr(R.fsio, "replace_path", lose_the_race)
    assert R._drop_unlocked(repo / ".git", admin) != ""
