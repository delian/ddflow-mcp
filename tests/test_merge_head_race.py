"""Shared fixtures and core merge-race put-back integration regressions.

The focused ``test_merge_head_race_*.py`` modules import these fixtures. A merge that loses
HEAD and cannot abort must restore only its own paths, preserve every peer path, and bound
retries; focused modules cover the same contract at each native filesystem boundary.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.infra import git as G
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _merge as M

RACE = "fatal: update_ref failed for ref 'HEAD': cannot lock ref 'HEAD': is at a but expected b"


def _run(repo: Path, *args: str) -> str:
    r = G.run(repo, *args)
    assert r.ok, r.err
    return r.out


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "proj"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "T")
    (repo / "shard.jsonl").write_text("1\n")
    (repo / "code.py").write_text("base\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "init")
    _run(repo, "checkout", "-q", "-b", "item")
    (repo / "code.py").write_text("item\n")
    (repo / "new.py").write_text("added by the item\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "item work")
    _run(repo, "checkout", "-q", "main")
    return repo


def _slow_git(monkeypatch, tmp_path: Path) -> None:
    """A real Git launcher slow enough to exercise subprocess timeouts on bounded test calls."""
    if os.name == "nt":
        pytest.skip("the slow-Git fixture uses a POSIX shell launcher")
    import shlex
    import shutil

    real = shutil.which("git")
    assert real
    bindir = tmp_path / "git-bin"
    bindir.mkdir()
    launcher = bindir / "git"
    launcher.write_text(f'#!/bin/sh\nsleep 0.05\nexec {shlex.quote(real)} "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def _racing_git(repo: Path, races: int):
    """W.git with the first ``races`` merges losing the HEAD race after staging, and the
    abort/reset failing while another agent's shard is dirty."""
    real = W.git
    left = {"races": races}

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            if left["races"] > 0:
                left["races"] -= 1
                staged = real(where, "merge", "--no-ff", "--no-commit", "item")
                assert staged.ok, staged.err
                (repo / "shard.jsonl").write_text("1\n2 another agent\n")  # concurrent append
                return G.GitResult(128, "", RACE)
        if args[:2] in (("merge", "--abort"), ("reset", "--merge")):
            return G.GitResult(128, "", "error: Entry 'shard.jsonl' not uptodate. Cannot merge.")
        return real(where, *args, **kw)

    return git


def _merge_staged_then_put_back(repo: Path):
    from ddflow.infra.worktree import _mergeroll as RB

    G.run(repo, "merge", "--no-ff", "--no-commit", "item")
    return RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))


def test_write_beneath_keeps_a_real_directory_fsync(tmp_path, monkeypatch):
    """O_PATH traversal must not silently disable the existing rename durability step."""
    import stat

    from ddflow.adapters import fsio_beneath as B

    if os.name == "nt":
        pytest.skip("directory fsync is not available on Windows")
    root = tmp_path / "durable"
    root.mkdir()
    root_identity = root.stat()
    synced = []
    real_fsync = os.fsync

    def observe(fd):
        real_fsync(fd)
        observed = os.fstat(fd)
        if stat.S_ISDIR(observed.st_mode) and (observed.st_dev, observed.st_ino) == (
            root_identity.st_dev,
            root_identity.st_ino,
        ):
            synced.append(fd)

    monkeypatch.setattr(os, "fsync", observe)

    B.write_beneath(root, "restored.txt", b"restored\n", mode=0o640)

    assert synced, "the destination directory was not fsynced"
    assert (root / "restored.txt").read_bytes() == b"restored\n"


def test_write_beneath_keeps_execute_only_root_refusal(tmp_path):
    """The shared write caller must not inherit merge-only execute-only traversal."""
    from ddflow.adapters import fsio_beneath as B

    if os.name == "nt":
        pytest.skip("mode-bit traversal denial is POSIX-specific")
    root = tmp_path / "execute-only"
    root.mkdir()
    root.chmod(0o300)
    try:
        try:
            with os.scandir(root):
                pass
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem or privilege level cannot manufacture directory denial")
        with pytest.raises(PermissionError):
            B.write_beneath(root, "restored.txt", b"must not be written\n")
        assert not (root / "restored.txt").exists()
    finally:
        root.chmod(0o700)


def test_a_lost_race_with_a_failed_abort_leaves_only_the_other_agents_change(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    head = _run(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(W, "git", _racing_git(repo, races=2))

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok
    assert _run(repo, "rev-parse", "HEAD") == head
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok, "MERGE_HEAD left"
    assert _run(repo, "diff", "--cached", "--name-only") == "", "the item's files stay staged"
    assert (repo / "code.py").read_text() == "base\n", "the item's file was left written"
    assert not (repo / "new.py").exists(), "the item's added file was left behind"
    assert (repo / "shard.jsonl").read_text() == "1\n2 another agent\n", "another agent's line"
    assert "put back" in r.err and "is left mid-merge" not in r.err


def test_one_lost_race_is_retried_and_lands(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(W, "git", _racing_git(repo, races=1))

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert r.ok, r.err
    assert _run(repo, "show", "HEAD:code.py") == "item"
    assert (repo / "shard.jsonl").read_text() == "1\n2 another agent\n"


def test_another_agents_staged_file_is_never_put_back(tmp_path, monkeypatch):
    """Only the paths the merged branch changed are the merge's; a file another agent
    stages while the merge is failing (worktree == index) keeps its staged and working copy.
    (git refuses to START a merge over staged changes, so the window is after the race.)"""
    repo = _repo(tmp_path)
    real = _racing_git(repo, races=2)
    seen = {"races": 0}

    def git(where, *args, **kw):
        r = real(where, *args, **kw)
        if args[:1] == ("merge",) and r.err == RACE:
            seen["races"] += 1
            if seen["races"] == 2:  # the retry lost too; another agent stages meanwhile
                (repo / "notes.md").write_text("theirs\n")
                assert G.run(repo, "add", "notes.md").ok
        return r

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok
    assert _run(repo, "diff", "--cached", "--name-only") == "notes.md"
    assert (repo / "notes.md").read_text() == "theirs\n"
    assert (repo / "code.py").read_text() == "base\n" and not (repo / "new.py").exists()


def test_a_merge_path_changed_since_it_was_written_is_reported_not_claimed_clean(
    tmp_path, monkeypatch
):
    repo = _repo(tmp_path)
    real = _racing_git(repo, races=2)

    def git(where, *args, **kw):
        r = real(where, *args, **kw)
        if args[:1] == ("merge",) and r.err == RACE:
            (repo / "new.py").write_text("touched by someone after the merge wrote it\n")
        return r

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok
    assert "new.py" in r.err and "is as it was" not in r.err
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok, "marker kept for a person"


def test_baebe9d55e9_peer_writes_between_validation_and_put_back_survive(tmp_path, monkeypatch):
    """The check and the restore/delete are separate: preserve both staged and untracked peers."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._is_merge_output

    def checked(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "code.py":
            (repo / path).write_text("peer staged after validation\n")
            assert G.run(repo, "add", path).ok
        if valid and path == "new.py":
            (repo / path).write_text("peer replacement after validation\n")
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", checked)

    _paths, problems = RB._put_back(repo, "item", start)

    assert (repo / "new.py").read_text() == "peer replacement after validation\n"
    assert (repo / "code.py").read_text() == "peer staged after validation\n"
    assert _run(repo, "show", ":code.py") == "peer staged after validation"
    assert all(any(path in problem for problem in problems) for path in ("code.py", "new.py"))
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert list(repo.glob(".ddflow-put-back-*")) == []


def test_scratch_setup_oserror_is_a_problem_not_an_exception(tmp_path, monkeypatch):
    """No scratch exists at setup failure, so the merge entry must remain exactly in place."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def denied(*_args, **_kwargs):
        raise PermissionError("scratch filesystem unavailable")

    monkeypatch.setattr(RB.RFS, "unused_dir", denied)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert problem
    assert (repo / "code.py").read_text() == "item\n"
    assert _run(repo, "show", ":code.py") == "item"


def test_an_error_after_lock_entry_is_not_misreported_as_acquisition_failure(tmp_path, monkeypatch):
    """Only an actual lock-entry OSError may claim that nothing was put back."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    def fail_after_entry(*_args, **_kwargs):
        raise PermissionError("fault after the lock was acquired")

    monkeypatch.setattr(RB, "_put_back_locked", fail_after_entry)

    with pytest.raises(PermissionError, match="after the lock was acquired"):
        RB._put_back(repo, "item", start)


def test_put_back_lock_oserror_is_a_problem_not_an_exception(tmp_path, monkeypatch):
    """An unavailable repository lock is a bounded refusal, not a traceback."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    def denied(*_args, **_kwargs):
        raise PermissionError("lock file unavailable")

    monkeypatch.setattr(RB.RFS, "file_lock", denied)

    paths, problems = RB._put_back(repo, "item", start)

    assert paths == [] and problems
    assert (repo / "code.py").read_text() == "item\n"
    assert _run(repo, "show", ":code.py") == "item"


def test_ba347_put_back_lists_paths_through_the_worktree_port(tmp_path, monkeypatch):
    """Ba347d7cd28: exact path listings use W.git, never the generic G helpers."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real = W.git
    listed = []

    def port(where, *args, **kw):
        if args[:1] == ("diff",) and kw.get("z"):
            listed.append((where, args, kw))
        return real(where, *args, **kw)

    def bypass(*args, **kwargs):
        raise AssertionError("mergeroll bypassed W.git for a path listing")

    monkeypatch.setattr(G, "paths", bypass)
    monkeypatch.setattr(G, "unmerged", bypass)
    monkeypatch.setattr(W, "git", port)

    paths, problems = RB._put_back(repo, "item", start)

    assert problems == [] and set(paths) == {"code.py", "new.py"}
    timeout = {"z": True, "timeout": G.LISTING_TIMEOUT}
    assert listed == [
        (repo, ("diff", "--name-only", "--no-renames", start, result), timeout),
        (repo, ("diff", "--cached", "--name-only", "--no-renames"), timeout),
        (repo, ("diff", "--name-only", "--diff-filter=U"), timeout),
    ]
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "new.py").exists()


def test_ba347_failed_worktree_path_listing_fails_closed(tmp_path, monkeypatch):
    """Ba347d7cd28: an unavailable listing is unknown, never an empty stage audit."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    real = W.git

    def port(where, *args, **kw):
        if args[:3] == ("diff", "--cached", "--name-only"):
            return W.GitResult(-1, "", "listing unavailable", unavailable=True)
        return real(where, *args, **kw)

    def bypass(*args, **kwargs):
        raise AssertionError("mergeroll bypassed W.git for a path listing")

    monkeypatch.setattr(G, "paths", bypass)
    monkeypatch.setattr(G, "unmerged", bypass)
    monkeypatch.setattr(W, "git", port)

    paths, problems = RB._put_back(repo, "item", start)

    assert paths == []
    assert problems == ["git could not list or recompute the merge's own paths; nothing put back"]
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").exists()
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_a_path_another_agent_restaged_after_the_merge_is_left_for_a_person(tmp_path, monkeypatch):
    """Same path, edited AND staged by someone after the merge wrote it: its staged copy is
    not the branch's, so it is not the merge's to put back."""
    repo = _repo(tmp_path)
    real = _racing_git(repo, races=2)
    seen = {"races": 0}

    def git(where, *args, **kw):
        r = real(where, *args, **kw)
        if args[:1] == ("merge",) and r.err == RACE:
            seen["races"] += 1
            if seen["races"] == 2:
                (repo / "code.py").write_text("another agent\n")
                assert G.run(repo, "add", "code.py").ok
        return r

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok and "code.py" in r.err
    assert (repo / "code.py").read_text() == "another agent\n"
    assert _run(repo, "show", ":code.py") == "another agent", "their staged copy was dropped"


def test_a_path_main_renamed_is_still_known_as_the_merges(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "mv", "code.py", "renamed.py")
    _run(repo, "commit", "-qm", "main renames code.py")

    result = RB._merge_result(repo, "HEAD", "item")
    assert result
    assert "renamed.py" in (RB._own_paths(repo, "HEAD", result) or [])


def test_a_path_both_sides_edited_is_put_back(tmp_path):
    """git auto-combines hunks from both sides: that combined blob is the merge's output."""
    repo = tmp_path / "proj"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "T")
    lines = [f"line {n}\n" for n in range(20)]
    (repo / "doc.md").write_text("".join(lines))
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "init")
    _run(repo, "checkout", "-q", "-b", "item")
    (repo / "doc.md").write_text("".join([*lines[:18], "item edit\n", *lines[19:]]))
    _run(repo, "commit", "-qam", "item")
    _run(repo, "checkout", "-q", "main")
    (repo / "doc.md").write_text("".join(["main edit\n", *lines[1:]]))
    _run(repo, "commit", "-qam", "main")
    before = (repo / "doc.md").read_text()

    paths, problems = _merge_staged_then_put_back(repo)

    assert problems == [] and paths == ["doc.md"]
    assert (repo / "doc.md").read_text() == before
    assert _run(repo, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_rename_target_holding_the_branchs_edit_is_put_back(tmp_path):
    repo = _repo(tmp_path)
    _run(repo, "mv", "code.py", "renamed.py")
    _run(repo, "commit", "-qm", "main renames code.py")

    paths, problems = _merge_staged_then_put_back(repo)

    assert problems == [] and "renamed.py" in paths
    assert (repo / "renamed.py").read_text() == "base\n"
    assert _run(repo, "status", "--porcelain", "--untracked-files=no") == ""


def test_the_merge_is_judged_against_the_head_it_started_from(tmp_path, monkeypatch):
    """The winner of the race touched one of the merge's paths too: the staged content was
    merged against the OLD head, so that is what it is compared with (ORIG_HEAD)."""
    repo = _repo(tmp_path)
    (repo / "shared.md").write_text("one\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "shared file")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync")
    (repo / "shared.md").write_text("one\nitem entry\n")
    _run(repo, "commit", "-qam", "item entry")
    _run(repo, "checkout", "-q", "main")
    real = W.git
    left = {"races": 2}

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            if left["races"]:
                left["races"] -= 1
                assert real(where, "merge", "--no-ff", "--no-commit", "item").ok
                # the winner: another agent commits a change to shared.md on main
                tmp = tmp_path / "other"
                if not tmp.exists():
                    assert real(repo, "worktree", "add", "-q", "--detach", str(tmp), "HEAD").ok
                    (tmp / "shared.md").write_text("winner\none\n")
                    assert real(tmp, "commit", "-qam", "winner").ok
                    sha = real(tmp, "rev-parse", "HEAD").out
                    assert real(repo, "update-ref", "refs/heads/main", sha).ok
                    # and another agent's git command rewrites the shared ORIG_HEAD slot
                    assert real(repo, "update-ref", "ORIG_HEAD", sha).ok
                return G.GitResult(128, "", RACE)
        if args[:2] in (("merge", "--abort"), ("reset", "--merge")):
            return G.GitResult(128, "", "error: Entry 'x' not uptodate. Cannot merge.")
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok
    assert "is as it was" in r.err, r.err
    assert _run(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "shared.md").read_text() == "winner\none\n"


def test_a_failed_squash_commit_with_a_failed_reset_puts_back_its_paths(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    real = W.git

    def git(where, *args, **kw):
        if args[:1] == ("commit",):
            return G.GitResult(128, "", RACE)
        if args[:2] == ("reset", "--merge"):
            return G.GitResult(128, "", "error: Entry 'x' not uptodate. Cannot merge.")
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)
    cfg = Config()
    cfg.worktree.merge_strategy = "squash"

    r = M._merge_here(repo, cfg, "item", "merge item")

    assert not r.ok and "put back" in r.err
    assert _run(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "code.py").read_text() == "base\n" and not (repo / "new.py").exists()


def test_a_same_commit_replacement_before_put_back_is_not_adopted_as_origin(tmp_path, monkeypatch):
    """Origin is the marker observed as this attempt finishes, not peer state at rollback."""
    repo = _repo(tmp_path)
    real = W.git
    real_after = M._after_lost_race
    replaced = []

    def losing_attempt(where, *args, **kw):
        if args[:3] == ("merge", "--no-ff", "-m"):
            staged = real(where, "merge", "--no-ff", "--no-commit", "item")
            assert staged.ok, staged.err
            return G.GitResult(128, "", RACE)
        return real(where, *args, **kw)

    def replace_before_put_back(*args, **kw):
        assert real(repo, "merge", "--quit").ok
        assert real(repo, "reset", "--merge").ok
        restarted = real(repo, "merge", "--no-ff", "--no-commit", "item")
        assert restarted.ok, restarted.err
        replaced.append(restarted)
        return real_after(*args, **kw)

    monkeypatch.setattr(W, "git", losing_attempt)
    monkeypatch.setattr(M, "_after_lost_race", replace_before_put_back)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert replaced
    assert not r.ok
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert _run(repo, "show", ":code.py") == "item"
    assert _run(repo, "show", ":new.py") == "added by the item"
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").read_text() == "added by the item\n"
