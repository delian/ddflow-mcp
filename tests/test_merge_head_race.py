"""Bb7272fbc5d: a merge that loses the HEAD race, and whose abort fails, leaves nothing staged.

Seen on shared main 2026-11-26: while `ddflow merge` ran, another agent committed its event
log, so git's merge commit failed (``cannot lock ref 'HEAD': is at X but expected Y``); the
abort then failed too (``Entry '.ddflow/events/aa-C.jsonl' not uptodate``), and the item's
files were left staged AND written into the primary checkout. The merge must put back ONLY
its own paths (never another agent's dirty file), clear its MERGE_HEAD, and retry the race
once.

The git port is faked around the real runner (`W.git`, the documented patch point): the
merge stages the branch for real and then fails as git did; the abort and reset fail as they
did; a concurrent agent leaves an unrelated tracked file dirty.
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


def test_b2f629796fa_a_kept_peer_path_is_never_lost_to_a_whole_tree_abort(tmp_path, monkeypatch):
    """A peer changed a merge-modified path before put-back, so that path is preserved.

    Unlike the older failed-abort fixtures, this abort really succeeds on the unfixed code
    and silently removes the peer's file. Protected rollback must refuse before calling it.
    """
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("ignored-peer.bin\n")
    _run(repo, "add", ".gitignore")
    _run(repo, "commit", "-qm", "ignore peer scratch")
    real = W.git
    aborts = []

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            staged = real(where, "merge", "--no-ff", "--no-commit", "item")
            assert staged.ok, staged.err
            (repo / "code.py").write_text("the peer's replacement\n")
            assert G.run(repo, "add", "code.py").ok
            (repo / "peer-staged.py").write_text("independent staged work\n")
            assert G.run(repo, "add", "peer-staged.py").ok
            (repo / "peer-untracked.txt").write_text("untracked work\n")
            (repo / "ignored-peer.bin").write_bytes(b"ignored peer state\x00")
            return G.GitResult(128, "", RACE)
        if args[:2] == ("merge", "--abort"):
            aborts.append(args)
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert (repo / "code.py").read_text() == "the peer's replacement\n"
    assert _run(repo, "show", ":code.py") == "the peer's replacement"
    assert aborts == [], "whole-tree abort discarded a path put-back had preserved"
    assert not r.ok and "code.py" in r.err, r.err
    assert "is as it was" not in r.err, "the protected failure was misreported as clean"
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok, "failure left visible"
    assert (repo / "new.py").exists() is False, "owned merge output was not restored"
    assert (repo / "shard.jsonl").read_text() == "1\n", "committed peer state changed"
    assert _run(repo, "show", ":peer-staged.py") == "independent staged work"
    assert (repo / "peer-untracked.txt").read_text() == "untracked work\n"
    assert (repo / "ignored-peer.bin").read_bytes() == b"ignored peer state\x00"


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


@pytest.mark.parametrize("path", ["code.py", "new.py"])
def test_a_peer_stage_after_index_ownership_check_is_never_overwritten(tmp_path, monkeypatch, path):
    """The index ownership check and its mutation must be one Git-lock transaction."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    original = RB._staged_entry
    calls = 0
    peer_stage = []

    def checked(tree, candidate):
        nonlocal calls
        entry = original(tree, candidate)
        calls += 1
        if candidate == path and calls == 2:  # the ownership check after capture
            (repo / path).write_bytes(b"unique peer index bytes\n")
            staged = G.run(repo, "add", path)
            peer_stage.append(staged)
            if staged.ok:  # the unfixed code has no index lock: make index/worktree differ
                (repo / path).write_bytes(b"different peer working bytes\n")
        return entry

    monkeypatch.setattr(RB, "_staged_entry", checked)

    problem = RB._put_back_one(repo, path, result, False, start)

    assert problem
    assert peer_stage and len(peer_stage) == 1
    if peer_stage[0].ok:
        assert _run(repo, "show", f":{path}") == "unique peer index bytes"
        assert (repo / path).read_bytes() == b"different peer working bytes\n"
    else:
        assert "index.lock" in peer_stage[0].err
        assert (repo / path).read_bytes() == b"unique peer index bytes\n"


def test_an_unavailable_ownership_listing_never_overwrites_a_peer_stage(tmp_path, monkeypatch):
    """An unreadable index is unknown, not a stage-0 absence owned by this put-back."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    _run(repo, "rm", "-q", "shard.jsonl")
    _run(repo, "commit", "-qm", "item deletes shard")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real = W.git
    real_atomic_write = RB.RFS.atomic_write
    calls = 0
    outcomes = []
    peer = b"unique peer bytes staged despite the failed ownership read\n"
    _slow_git(monkeypatch, tmp_path)

    def stage_immediately_before_lock(path, *args, **kw):
        if Path(path).name == "index.lock":
            (repo / "shard.jsonl").write_bytes(peer)
            assert real(repo, "add", "shard.jsonl").ok
        return real_atomic_write(path, *args, **kw)

    def fail_ownership_listing(where, *args, **kw):
        nonlocal calls
        if args[:2] == ("ls-files", "-s") and args[-1:] == (RB._literal("shard.jsonl"),):
            calls += 1
            if calls == 2:  # locked ownership validation, after the peer has staged
                result = real(where, *args, **{**kw, "timeout": 0.001})
                outcomes.append(result)
                return result
        return real(where, *args, **kw)

    monkeypatch.setattr(RB.RFS, "atomic_write", stage_immediately_before_lock)
    monkeypatch.setattr(W, "git", fail_ownership_listing)

    problem = RB._put_back_one(repo, "shard.jsonl", result, False, start)

    assert problem
    assert calls >= 2
    assert outcomes and outcomes[0].unavailable and outcomes[0].timed_out
    assert _run(repo, "show", ":shard.jsonl") == peer.decode().rstrip("\n")
    assert (repo / "shard.jsonl").read_bytes() == peer


def test_disappeared_path_with_unreadable_result_is_not_a_merge_deletion(tmp_path, monkeypatch):
    """Only a successfully-read absent result permits restoring a peer-deleted work path."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    original = RB._is_merge_output
    real = W.git
    disappeared = False
    outcomes = []
    _slow_git(monkeypatch, tmp_path)

    def delete_after_validation(tree, path, result, conflicted, start="HEAD"):
        nonlocal disappeared
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "code.py":
            (repo / path).unlink()
            disappeared = True
        return valid

    def timeout_only_the_first_absent_lookup(where, *args, **kw):
        result_query = args[:2] == ("ls-tree", result) and args[-1:] == (RB._literal("code.py"),)
        absent_query = args[:3] == ("rev-parse", "-q", "--verify") and f"{result}:code.py" in args
        if disappeared and not outcomes and (result_query or absent_query):
            outcome = real(where, *args, **{**kw, "timeout": 0.001})
            outcomes.append(outcome)
            return outcome
        return real(where, *args, **kw)

    monkeypatch.setattr(RB, "_is_merge_output", delete_after_validation)
    monkeypatch.setattr(W, "git", timeout_only_the_first_absent_lookup)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert problem
    assert outcomes and outcomes[0].unavailable and outcomes[0].timed_out
    assert not (repo / "code.py").exists()


def test_an_unreadable_merge_result_never_owns_a_peer_index_change(tmp_path, monkeypatch):
    """A failed result-tree listing is unknown, not a legitimate empty result entry."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real = W.git
    real_atomic_write = RB.RFS.atomic_write
    unavailable = False
    outcomes = []
    _slow_git(monkeypatch, tmp_path)

    def peer_deletes_stage_before_lock(path, *args, **kw):
        nonlocal unavailable
        if Path(path).name == "index.lock":
            assert real(repo, "update-index", "--force-remove", "code.py").ok
            unavailable = True
        return real_atomic_write(path, *args, **kw)

    def fail_locked_result_listing(where, *args, **kw):
        if (
            unavailable
            and args[:2] == ("ls-tree", result)
            and args[-1:] == (RB._literal("code.py"),)
        ):
            outcome = real(where, *args, **{**kw, "timeout": 0.001})
            outcomes.append(outcome)
            return outcome
        return real(where, *args, **kw)

    monkeypatch.setattr(RB.RFS, "atomic_write", peer_deletes_stage_before_lock)
    monkeypatch.setattr(W, "git", fail_locked_result_listing)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert problem
    assert outcomes and outcomes[0].unavailable and outcomes[0].timed_out
    assert _run(repo, "ls-files", "-s", "--", "code.py") == ""
    assert (repo / "code.py").read_bytes() == b"item\n"


def test_put_back_uses_one_immutable_head_for_index_kind_and_worktree_bytes(tmp_path, monkeypatch):
    """A HEAD transition cannot combine an old file kind with a new symlink blob."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real = W.git
    moved = False

    def move_head_after_listing(where, *args, **kw):
        nonlocal moved
        r = real(where, *args, **kw)
        if args[:1] == ("ls-tree",) and args[1:2] in (("HEAD",), (start,)) and not moved:
            moved = True
            winner = tmp_path / "winner"
            assert real(repo, "worktree", "add", "-q", "--detach", str(winner), start).ok
            (winner / "code.py").unlink()
            (winner / "code.py").symlink_to("winner-target")
            assert real(winner, "add", "code.py").ok
            assert real(winner, "commit", "-qm", "winner changes file type").ok
            sha = real(winner, "rev-parse", "HEAD").out
            assert real(repo, "update-ref", "refs/heads/main", sha, start).ok
        return r

    monkeypatch.setattr(W, "git", move_head_after_listing)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert moved and problem == ""
    assert _run(repo, "ls-files", "-s", "--", "code.py").startswith("100644")
    assert not (repo / "code.py").is_symlink()
    assert (repo / "code.py").read_text() == "base\n"


def test_returning_a_peer_capture_preserves_its_inode_and_metadata(tmp_path, monkeypatch):
    """Protected non-merge output is returned, not copied into a different inode."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._is_merge_output
    alias = tmp_path / "peer-hard-link"
    expected = {}

    def checked(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "code.py":
            (repo / path).write_text("peer replacement with inode metadata\n")
            (repo / path).chmod(0o640)
            os.utime(repo / path, ns=(1_234_567_890_000_000_000, 1_234_567_890_000_000_000))
            os.link(repo / path, alias)
            expected["stat"] = (repo / path).stat()
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", checked)

    _paths, problems = RB._put_back(repo, "item", start)
    after = (repo / "code.py").stat()
    before = expected["stat"]

    assert any("code.py" in problem for problem in problems)
    assert after.st_ino == before.st_ino == alias.stat().st_ino
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_mode == before.st_mode
    assert not list(repo.glob(".ddflow-put-back-*"))


def test_an_interrupt_after_capture_returns_the_entry_before_propagating(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def interrupt(*_args, **_kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(RB, "_result_entry", interrupt)

    with pytest.raises(KeyboardInterrupt):
        RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert (repo / "code.py").read_text() == "item\n"
    assert not list(repo.glob(".ddflow-put-back-*"))


def test_put_back_recovers_an_entry_left_by_an_uncatchable_termination(tmp_path):
    """The original relative path is recoverable even without an in-process exception."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "code.py").write_text("unique peer bytes captured before a crash\n")
    result = RB._merge_result(repo, start, "item")
    assert result
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem  # capture returned to the caller, then the process "died"

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("code.py" in problem for problem in problems)
    assert (repo / "code.py").read_text() == "unique peer bytes captured before a crash\n"
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


@pytest.mark.parametrize("path", [".gitignore", "nested/.gitignore"])
def test_crash_recovery_restores_root_and_nested_gitignore_captures(tmp_path, path):
    """Scratch ignore metadata cannot collide with, or hide, a captured repository path."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("*.tmp\n")
    _run(repo, "add", "-f", path)
    _run(repo, "commit", "-qm", f"item adds {path}")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target.write_text("unique peer ignore rules\n")

    capture, problem = RB._capture_for_put_back(repo, path, result, False, start)
    assert capture and problem  # a changed peer entry, stranded as if the process now died
    assert not target.exists()

    _paths, problems = RB._put_back(repo, "item", start)

    assert target.read_text() == "unique peer ignore rules\n"
    assert any(path in message for message in problems)
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


def test_recovery_ignores_an_unowned_matching_directory(tmp_path):
    """A name prefix is not ownership evidence, and unknown directories are never deleted."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    unknown = repo / ".ddflow-put-back-notes"
    unknown.mkdir()
    (unknown / "design.md").write_text("not a ddflow capture\n")

    RB._put_back(repo, "item", start)

    assert (unknown / "design.md").read_text() == "not a ddflow capture\n"
    assert not (repo / "design.md").exists()


def test_recovery_ignores_an_unowned_binary_marker_without_reading_it_as_text(tmp_path):
    """Unknown marker bytes/types are not ownership evidence and cannot abort the put-back."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    unknown = repo / ".ddflow-put-back-binary"
    payload = unknown / "payload"
    payload.mkdir(parents=True)
    (unknown / "CAPTURE").write_bytes(b"\xff" * 100_000)
    (payload / "design.md").write_text("unknown large binary marker\n")

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert (payload / "design.md").read_text() == "unknown large binary marker\n"
    assert not (repo / "design.md").exists()


def test_a_suppressed_capture_type_probe_is_not_confirmed_empty_recovery(tmp_path, monkeypatch):
    """A false-looking captured entry is unknown, not permission to delete an empty scratch."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("only known peer bytes\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    real_rglob = Path.rglob
    real_is_file = Path.is_file

    def include_capture(self, *args, **kwargs):
        if self == capture[0] / "payload":
            return iter([capture[1]])
        return real_rglob(self, *args, **kwargs)

    def suppressed_type_probe(self):
        if self == capture[1]:
            return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "rglob", include_capture)
    monkeypatch.setattr(Path, "is_file", suppressed_type_probe)

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems
    if capture[0].exists():
        assert (capture[1]).read_text() == "only known peer bytes\n"
    else:
        assert (repo / "code.py").read_text() == "only known peer bytes\n"


def test_an_unreadable_abandoned_payload_is_retained_not_raised(tmp_path):
    """A denied capture scan is an actionable retained recovery, never an empty cleanup."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("peer capture whose payload becomes unreadable\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    payload = capture[0] / "payload"
    previous_mode = payload.stat().st_mode & 0o777
    payload.chmod(0)
    try:
        try:
            with os.scandir(payload):
                pass
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem or privilege level cannot manufacture directory denial")
        _paths, problems = RB._put_back(repo, "item", start)
    finally:
        payload.chmod(previous_mode)

    assert any(str(capture[0]) in message and "for a person" in message for message in problems)
    assert (capture[1]).read_text() == "peer capture whose payload becomes unreadable\n"


def test_restart_recovery_does_not_steal_a_live_capture(tmp_path, monkeypatch):
    """A concurrent put-back's in-flight capture is not mistaken for a crashed one."""
    import threading

    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._capture_for_put_back
    entered = threading.Event()
    release = threading.Event()
    captured = {}

    def pause_live_capture(tree, path, result, conflicted, start):
        capture, problem = original(tree, path, result, conflicted, start)
        if path == "code.py" and not problem and not entered.is_set():
            captured["scratch"] = capture[0]
            entered.set()
            assert release.wait(5)
        return capture, problem

    monkeypatch.setattr(RB, "_capture_for_put_back", pause_live_capture)
    first = threading.Thread(target=lambda: RB._put_back(repo, "item", start))
    first.start()
    assert entered.wait(5)
    try:
        RB._put_back(repo, "item", start)
        live_scratch_survived = captured["scratch"].exists()
    finally:
        release.set()
        first.join(5)

    assert not first.is_alive()
    assert live_scratch_survived


def test_unavailable_symlink_config_never_changes_a_regular_file_into_a_link(tmp_path, monkeypatch):
    """A failed capability query is unknown, never permission to select another path type."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "setup.ps1").symlink_to("./base.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "main adds a symlink")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync the shared symlink")
    (repo / "setup.ps1").unlink()
    (repo / "setup.ps1").symlink_to("./item.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "item changes the symlink")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "config", "--bool", "core.symlinks", "false").ok
    _run(repo, "checkout", "-q", "item")
    assert (repo / "setup.ps1").is_file() and not (repo / "setup.ps1").is_symlink()
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real = W.git
    queries = 0

    def sometimes_unavailable(where, *args, **kw):
        nonlocal queries
        if args[:3] == ("config", "--type=bool", "core.symlinks"):
            queries += 1
            if queries == 3:  # the restoration query, after capture validation succeeded
                return G.GitResult(-1, "", "config unavailable", unavailable=True)
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", sometimes_unavailable)

    problem = RB._put_back_one(repo, "setup.ps1", result, False, start)

    assert queries >= 3
    assert problem
    assert (repo / "setup.ps1").is_file() and not (repo / "setup.ps1").is_symlink()


def test_core_symlinks_false_rejects_a_same_target_peer_symlink(tmp_path, monkeypatch):
    """Git's regular-file representation is not interchangeable with a peer's real symlink."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "setup.ps1").symlink_to("./base.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "main adds a symlink")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync the shared symlink")
    (repo / "setup.ps1").unlink()
    (repo / "setup.ps1").symlink_to("./item.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "item changes the symlink")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "config", "--bool", "core.symlinks", "false").ok
    _run(repo, "checkout", "-q", "item")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    original = RB._is_merge_output

    def replace_validated_regular_file(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "setup.ps1":
            (repo / path).unlink()
            (repo / path).symlink_to("./item.ps1")
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", replace_validated_regular_file)

    problem = RB._put_back_one(repo, "setup.ps1", result, False, start)

    assert problem
    assert (repo / "setup.ps1").is_symlink()
    assert os.readlink(repo / "setup.ps1") == "./item.ps1"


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


def test_restore_refuses_a_symlinked_parent_instead_of_writing_outside(tmp_path, monkeypatch):
    """Exclusive leaf creation must also protect every destination parent component."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "nested").mkdir()
    (repo / "nested" / "tool.py").write_text("base nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "main adds nested tool")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync nested tool")
    (repo / "nested" / "tool.py").write_text("item nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "item changes nested tool")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    original = RB._capture_for_put_back
    external = tmp_path / "external"
    external.mkdir()

    def replace_parent_after_capture(tree, path, result, conflicted, start):
        capture, problem = original(tree, path, result, conflicted, start)
        if path == "nested/tool.py" and not problem:
            (repo / "nested").rmdir()
            (repo / "nested").symlink_to(external, target_is_directory=True)
        return capture, problem

    monkeypatch.setattr(RB, "_capture_for_put_back", replace_parent_after_capture)

    problem = RB._put_back_one(repo, "nested/tool.py", result, False, start)

    assert problem
    assert not (external / "tool.py").exists()


def test_capture_return_creates_no_directory_beneath_a_peer_parent_symlink(tmp_path):
    """Parent creation itself must stay beneath a verified no-follow descriptor."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    (repo / "nested" / "deep").mkdir(parents=True)
    target = repo / "nested" / "deep" / "tool.py"
    target.write_text("item nested\n")
    _run(repo, "add", "nested/deep/tool.py")
    _run(repo, "commit", "-qm", "item adds deeply nested tool")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target.write_text("unique captured peer\n")
    capture, problem = RB._capture_for_put_back(repo, "nested/deep/tool.py", result, False, start)
    assert capture and problem
    external = tmp_path / "outside-return"
    external.mkdir()
    (repo / "nested" / "deep").rmdir()
    (repo / "nested").rmdir()
    (repo / "nested").symlink_to(external, target_is_directory=True)

    reason = RB._return_capture(repo, "nested/deep/tool.py", capture, "recovery test")

    assert reason
    assert not (external / "deep").exists()
    assert (capture[1]).read_text() == "unique captured peer\n"


def test_an_unreadable_capture_marker_is_unknown_not_anonymous(tmp_path):
    """Denied ownership evidence names retained recovery instead of silently skipping it."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("peer bytes behind an unreadable marker\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    marker = capture[0] / "CAPTURE"
    previous_mode = marker.stat().st_mode & 0o777
    marker.chmod(0)
    try:
        try:
            marker.read_bytes()
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem or privilege level cannot manufacture marker denial")
        _paths, problems = RB._put_back(repo, "item", start)
    finally:
        marker.chmod(previous_mode)

    assert any(str(capture[0]) in message and "for a person" in message for message in problems)
    assert (capture[1]).read_text() == "peer bytes behind an unreadable marker\n"


def test_capture_refuses_source_parent_symlink_instead_of_moving_external_file(
    tmp_path, monkeypatch
):
    """The capture source parent needs the same no-follow guarantee as publication."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "nested").mkdir()
    (repo / "nested" / "tool.py").write_text("base nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "main adds nested tool")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync nested tool")
    (repo / "nested" / "tool.py").write_text("item nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "item changes nested tool")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    original = RB._is_merge_output
    external = tmp_path / "external-source"
    external.mkdir()
    victim = external / "tool.py"
    victim.write_text("unique external file that must not move\n")

    def replace_source_parent(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "nested/tool.py":
            (repo / "nested").rename(repo / "nested-original")
            (repo / "nested").symlink_to(external, target_is_directory=True)
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", replace_source_parent)

    problem = RB._put_back_one(repo, "nested/tool.py", result, False, start)

    assert problem
    assert victim.read_text() == "unique external file that must not move\n"
    assert (repo / "nested-original" / "tool.py").read_text() == "item nested\n"


def test_unsupported_hardlink_fallback_cannot_chmod_a_peer_replacement(tmp_path, monkeypatch):
    """No-hardlink restoration retains capture and never chmods a pathname owned by a peer."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "tool.sh").write_text("base executable\n")
    (repo / "tool.sh").chmod(0o755)
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "main adds executable")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync executable")
    (repo / "tool.sh").write_text("item executable\n")
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "item changes executable")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_chmod = os.chmod
    target = repo / "tool.sh"
    victim = tmp_path / "peer-target"
    victim.write_text("peer bytes\n")
    victim.chmod(0o640)

    def no_links(*_args, **_kwargs):
        raise OSError("hard links unsupported")

    def peer_replaces_at_fallback_chmod(path, mode, *args, **kwargs):
        if Path(path) == target:
            target.unlink()
            target.symlink_to(victim)
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(os, "chmod", peer_replaces_at_fallback_chmod)

    problem = RB._put_back_one(repo, "tool.sh", result, False, start)

    assert problem
    assert victim.read_text() == "peer bytes\n"
    assert victim.stat().st_mode & 0o777 == 0o640


def test_a_peer_path_created_during_restore_is_not_replaced_or_removed(tmp_path, monkeypatch):
    """The still-later capture-to-restore boundary is protected by the final operations too."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._capture_for_put_back

    def capture(tree, path, result, conflicted, start):
        saved, problem = original(tree, path, result, conflicted, start)
        if not problem and path in {"code.py", "new.py"}:
            (repo / path).write_text(f"late peer replacement of {path}\n")
        return saved, problem

    monkeypatch.setattr(RB, "_capture_for_put_back", capture)

    _paths, problems = RB._put_back(repo, "item", start)

    assert (repo / "code.py").read_text() == "late peer replacement of code.py\n"
    assert (repo / "new.py").read_text() == "late peer replacement of new.py\n"
    assert all(any(path in problem for problem in problems) for path in ("code.py", "new.py"))
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_a_symlink_merge_output_is_captured_without_losing_its_path_type(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / ".gitattributes").write_text("*.ps1 working-tree-encoding=UTF-16LE\n")
    _run(repo, "add", ".gitattributes")
    _run(repo, "commit", "-qm", "configure path filters")
    start = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "item")
    (repo / "setup.ps1").symlink_to("./real.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "add filtered-path symlink")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    paths, problems = RB._put_back(repo, "item", start)

    assert "setup.ps1" in paths
    assert not (repo / "setup.ps1").exists() and not (repo / "setup.ps1").is_symlink()
    assert problems == []
    assert list(repo.glob(".ddflow-put-back-*")) == []

    assert G.run(repo, "config", "--bool", "core.symlinks", "false").ok
    _run(repo, "checkout", "-q", "item")  # Git itself materializes the regular-file form
    assert (repo / "setup.ps1").is_file() and not (repo / "setup.ps1").is_symlink()
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    assert (repo / "setup.ps1").is_file() and not (repo / "setup.ps1").is_symlink()
    start = _run(repo, "rev-parse", "HEAD")

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert not (repo / "setup.ps1").exists()


def test_a_peer_symlink_created_after_validation_returns_to_its_own_path(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._is_merge_output
    alias = tmp_path / "peer-symlink-alias"
    expected = {}

    def checked(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "code.py":
            (repo / path).unlink()
            (repo / path).symlink_to("./peer-target")
            os.link(repo / path, alias, follow_symlinks=False)
            expected["inode"] = (repo / path).lstat().st_ino
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", checked)

    _paths, problems = RB._put_back(repo, "item", start)

    assert (repo / "code.py").is_symlink()
    assert os.readlink(repo / "code.py") == "./peer-target"
    assert (repo / "code.py").lstat().st_ino == expected["inode"] == alias.lstat().st_ino
    assert any("code.py" in problem for problem in problems)
    assert not list(repo.glob(".ddflow-put-back-*"))


def test_crash_recovery_recreates_a_nested_symlink_parent(tmp_path):
    """The exact link entry can return even after its original parent disappeared."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    (repo / "nested").mkdir()
    (repo / "nested" / "link").symlink_to("./item-target")
    _run(repo, "add", "nested/link")
    _run(repo, "commit", "-qm", "item adds nested link")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    link = repo / "nested" / "link"
    link.unlink()
    link.symlink_to("./peer-target")

    capture, problem = RB._capture_for_put_back(repo, "nested/link", result, False, start)
    assert capture and problem
    (repo / "nested").rmdir()

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("nested/link" in message for message in problems)
    assert link.is_symlink() and os.readlink(link) == "./peer-target"
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


def test_unavailable_core_file_mode_is_not_silently_treated_as_enabled(tmp_path, monkeypatch):
    """A timed-out capability query refuses with the exact unknown configuration name."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    assert G.run(repo, "config", "--bool", "core.fileMode", "false").ok
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").chmod(0o755)  # Git ignores this when fileMode is confirmed false
    real = W.git
    outcomes = []
    _slow_git(monkeypatch, tmp_path)

    def timeout_file_mode(where, *args, **kw):
        if args[:3] == ("config", "--type=bool", "core.fileMode"):
            outcome = real(where, *args, **{**kw, "timeout": 0.001})
            outcomes.append(outcome)
            return outcome
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", timeout_file_mode)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert "core.fileMode" in problem
    assert outcomes and outcomes[0].unavailable and outcomes[0].timed_out
    assert (repo / "code.py").read_text() == "item\n"


def test_put_back_uses_git_owner_execute_and_core_file_mode_semantics(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "code.py").chmod(0o654)  # group/other x is not Git's executable bit

    paths, problems = RB._put_back(repo, "item", start)

    assert "code.py" in paths
    assert problems == []
    assert (repo / "code.py").read_text() == "base\n"

    _run(repo, "checkout", "-q", "item")
    (repo / "tool.sh").write_text("#!/bin/sh\n")
    (repo / "tool.sh").chmod(0o755)
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "add executable tool")
    assert _run(repo, "ls-files", "-s", "tool.sh").startswith("100755")
    assert G.run(repo, "config", "--bool", "core.fileMode", "false").ok
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "tool.sh").chmod(0o644)

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert not (repo / "tool.sh").exists()


def test_file_mode_probe_stays_in_the_destination_directory(tmp_path, monkeypatch):
    """A destination's ACL/mount defaults cannot be inferred from unrelated temp storage."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "nested").mkdir()
    (repo / "nested" / "tool.py").write_text("base nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "main adds nested tool")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync nested tool")
    (repo / "nested" / "tool.py").write_text("item nested\n")
    _run(repo, "add", "nested/tool.py")
    _run(repo, "commit", "-qm", "item changes nested tool")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def wrong_probe_directory(*_args, **_kwargs):
        raise AssertionError("mode must be probed at the destination, not unrelated scratch")

    monkeypatch.setattr(RB.RFS, "scratch_dir", wrong_probe_directory)
    problem = RB._put_back_one(repo, "nested/tool.py", result, False, start)

    assert problem == ""
    assert (repo / "nested" / "tool.py").read_text() == "base nested\n"


def test_restoring_a_long_git_leaf_does_not_enlarge_its_name(tmp_path):
    """The temporary basename is independent of a valid NAME_MAX-boundary destination."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    name = "n" * 240
    (repo / name).write_text("long base file\n")
    _run(repo, "add", name)
    _run(repo, "commit", "-qm", "main adds valid long leaf")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync long leaf")
    (repo / name).write_text("long item file\n")
    _run(repo, "add", name)
    _run(repo, "commit", "-qm", "item changes long leaf")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    problem = RB._put_back_one(repo, name, result, False, start)

    assert problem == ""
    assert (repo / name).read_text() == "long base file\n"
    assert _run(repo, "show", f":{name}") == "long base file"


def test_restoring_the_only_file_recreates_a_git_mode_directory(tmp_path):
    """A HEAD directory pruned by the merge returns as 0777 filtered by umask."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "nested").mkdir()
    (repo / "nested" / "only.py").write_text("only base file\n")
    _run(repo, "add", "nested/only.py")
    _run(repo, "commit", "-qm", "main adds sole nested file")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync sole nested file")
    _run(repo, "rm", "-q", "nested/only.py")
    _run(repo, "commit", "-qm", "item deletes sole nested file")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    assert not (repo / "nested").exists()
    before = os.umask(0o027)
    try:
        problem = RB._put_back_one(repo, "nested/only.py", result, False, start)
    finally:
        os.umask(before)

    assert problem == ""
    assert (repo / "nested" / "only.py").read_text() == "only base file\n"
    assert (repo / "nested").stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize(("mask", "expected"), [(0o077, 0o700), (0o400, 0o377)])
def test_head_executable_restore_honours_umask(tmp_path, mask, expected):
    """Executable creation applies 0777 through the process umask before publication."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "tool.sh").write_text("base executable\n")
    (repo / "tool.sh").chmod(0o755)
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "main adds executable")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync executable")
    (repo / "tool.sh").write_text("item executable\n")
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "item changes executable")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    before = os.umask(mask)
    try:
        problem = RB._put_back_one(repo, "tool.sh", result, False, start)
    finally:
        os.umask(before)

    assert problem == ""
    assert _run(repo, "show", ":tool.sh") == "base executable"
    assert (repo / "tool.sh").stat().st_mode & 0o777 == expected
    assert list(repo.glob(".ddflow-put-back-*")) == []

    from ddflow.services import tmproot as TR

    measured = TR.usage(tmp_path)
    assert measured.error == ""
    assert not measured.truncated
    assert (repo / "tool.sh") in tmp_path.rglob("tool.sh")


def test_successful_put_back_reports_capture_cleanup_permission_error(tmp_path, monkeypatch):
    """A real cleanup denial remains an explicit problem after HEAD was restored."""
    if os.name == "nt":
        pytest.skip("directory mode denial is POSIX-specific")
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_restore = RB._restore_head_exclusive
    previous_mode = repo.stat().st_mode & 0o777

    def deny_final_scratch_removal(*args):
        problem = real_restore(*args)
        if not problem:
            repo.chmod(0o500)  # the capture contents can go, but its root cannot be unlinked
        return problem

    monkeypatch.setattr(RB, "_restore_head_exclusive", deny_final_scratch_removal)
    try:
        problem = RB._put_back_one(repo, "code.py", result, False, start)
    finally:
        repo.chmod(previous_mode)

    assert "could not remove capture" in problem
    assert "Permission denied" in problem
    assert (repo / "code.py").read_text() == "base\n"
    assert len(list(repo.glob(".ddflow-put-back-*"))) == 1


def test_capture_never_reuses_or_removes_a_preexisting_peer_scratch(tmp_path, monkeypatch):
    """A name reservation race cannot turn somebody else's directory into capture state."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    peer = repo / ".ddflow-put-back-peer"
    peer.mkdir()
    (peer / "notes.txt").write_text("pre-existing peer data\n")
    peer.chmod(0o700)
    monkeypatch.setattr(RB.RFS, "unused_dir", lambda *_args: peer)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert "could not create protected capture" in problem
    assert (peer / "notes.txt").read_text() == "pre-existing peer data\n"
    if os.name != "nt":
        assert peer.stat().st_mode & 0o777 == 0o700
    assert list(peer.iterdir()) == [peer / "notes.txt"]
    assert (repo / "code.py").read_text() == "item\n"


def test_capture_permission_failure_is_explicit_without_unsafe_cleanup(tmp_path, monkeypatch):
    """A failed fresh setup is named, never removed through a replaceable pathname."""
    if os.name == "nt":
        pytest.skip("POSIX directory permission denial is required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-denied"

    def denied(_fd):
        raise PermissionError("directory permissioning unsupported")

    monkeypatch.setattr(RB, "_chmod_capture_fd", denied)
    with pytest.raises(PermissionError, match="unsupported") as caught:
        RB._new_capture_dir(candidate)

    assert candidate.exists()
    assert any("automatic removal" in note for note in caught.value.__notes__)


def test_capture_permissioning_never_chmods_a_replacement_symlink_target(tmp_path, monkeypatch):
    """The chmod retains its opened directory even if a peer replaces its pathname."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and symlink mode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-race"
    moved = tmp_path / "moved-capture"
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "notes.txt").write_text("peer target must stay private\n")
    victim.chmod(0o750)
    real_open = os.open
    swapped = []

    def open_then_replace(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.symlink_to(victim, target_is_directory=True)
            swapped.append((candidate, moved))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the descriptor-to-chmod replacement window was not exercised"
    assert victim.stat().st_mode & 0o777 == 0o750
    assert (victim / "notes.txt").read_text() == "peer target must stay private\n"
    assert moved.is_dir()


def test_capture_permissioning_never_chmods_a_preopen_directory_replacement(tmp_path, monkeypatch):
    """A peer directory swapped in before open is rejected before its mode can change."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-before-open"
    moved = tmp_path / "moved-capture"
    real_open = os.open
    swapped = []

    def replace_then_open(path, *args, **kwargs):
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)
            swapped.append((candidate, moved))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_then_open)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the pre-open directory replacement window was not exercised"
    assert candidate.stat().st_mode & 0o777 == 0o750
    assert list(candidate.iterdir()) == []
    assert moved.is_dir()


def test_capture_dir_is_owner_readable_and_private_under_umask0400(tmp_path):
    """The descriptor path applies exactly 0700 and permits an immediate directory read."""
    if os.name == "nt":
        pytest.skip("POSIX mode and umask semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-private"
    before = os.umask(0o400)
    try:
        RB._new_capture_dir(candidate)
    finally:
        os.umask(before)

    assert candidate.stat().st_mode & 0o777 == 0o700
    with os.scandir(candidate) as entries:
        assert list(entries) == []


def test_capture_creation_without_execute_only_open_uses_process_local_umask(tmp_path, monkeypatch):
    """Portable creation never changes the parent's or another thread's umask."""
    if os.name == "nt":
        pytest.skip("POSIX process umask semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    candidate = tmp_path / ".ddflow-put-back-fallback"
    before = os.umask(0o400)
    try:
        RB._new_capture_dir(candidate)
        active_mask = os.umask(before)
        os.umask(active_mask)
    finally:
        os.umask(before)

    assert active_mask == 0o400
    assert candidate.stat().st_mode & 0o777 == 0o700


def test_capture_fallback_rejects_a_directory_replaced_after_child_creation(tmp_path, monkeypatch):
    """The child's inode evidence, not a peer's matching mode, admits fallback creation."""
    if os.name == "nt":
        pytest.skip("POSIX process umask and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    candidate = tmp_path / ".ddflow-put-back-fallback-race"
    moved = tmp_path / "moved-fallback-capture"
    real_run = RB.P.run
    swapped = []

    def create_then_replace(*args, **kwargs):
        result = real_run(*args, **kwargs)
        if not swapped:
            candidate.rename(moved)
            candidate.mkdir(mode=0o700)
            swapped.append((candidate, moved))
        return result

    monkeypatch.setattr(RB.P, "run", create_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the post-child fallback replacement window was not exercised"
    assert candidate.is_dir() and moved.is_dir()


def test_capture_permission_failure_preserves_an_empty_peer_replacement(tmp_path, monkeypatch):
    """Identity failure is never permission to rmdir the peer's replacement directory."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-empty-race"
    moved = tmp_path / "moved-capture"
    real_open = os.open
    swapped = []

    def open_then_replace(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)  # a peer's new, empty directory, not our inode
            swapped.append((candidate, moved))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the empty-directory replacement window was not exercised"
    assert candidate.is_dir() and not candidate.is_symlink()
    assert list(candidate.iterdir()) == []
    assert candidate.stat().st_mode & 0o777 == 0o750
    assert moved.is_dir()


def test_capture_setup_failure_preserves_a_replaced_payload_tree(tmp_path, monkeypatch):
    """Caller cleanup must not recursively remove a replacement it did not create."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    if not any(getattr(os, name, None) for name in ("O_PATH", "O_EXEC", "O_SEARCH")):
        pytest.skip("this caller-level replacement uses the descriptor creation seam")
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_open = os.open
    replaced = []

    def open_then_replace_payload(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        candidate = Path(path) if isinstance(path, (str, os.PathLike)) else None
        if (
            candidate is not None
            and candidate.name == RB._CAPTURE_PAYLOAD
            and candidate.parent.name.startswith(".ddflow-put-back-")
            and not replaced
        ):
            moved = candidate.with_name("moved-payload")
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)
            (candidate / "peer.txt").write_text("peer payload survives\n")
            (candidate / "peer.txt").chmod(0o600)
            replaced.append((candidate, moved))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace_payload)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert capture is None and "could not create protected capture" in problem
    assert replaced, "the caller-level payload replacement was not exercised"
    peer = replaced[0][0]
    assert (peer / "peer.txt").read_text() == "peer payload survives\n"
    assert peer.stat().st_mode & 0o777 == 0o750

    _paths, _problems = RB._put_back(repo, "item", start)

    assert (peer / "peer.txt").read_text() == "peer payload survives\n"
    assert not (repo / "peer.txt").exists()


def test_final_marker_failure_returns_the_captured_entry(tmp_path, monkeypatch):
    """A move followed by finalization failure restores the entry before reporting."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_write = RB.RFS.atomic_write

    def fail_final_marker(path, data, *args, **kwargs):
        if Path(path).name == RB._CAPTURE_MARKER and data == RB._CAPTURE_FORMAT:
            raise OSError(28, "capture marker filesystem full")
        return real_write(path, data, *args, **kwargs)

    monkeypatch.setattr(RB.RFS, "atomic_write", fail_final_marker)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert capture is None and "could not finalize" in problem
    assert (repo / "code.py").read_text() == "item\n"
    assert list(repo.glob(".ddflow-put-back-*")) == []


def test_failed_move_is_an_explicit_pending_capture_not_empty_recovery(tmp_path, monkeypatch):
    """When no entry was captured, recovery retains and names the pending tree."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def denied(_src, _dst):
        raise PermissionError("capture move denied")

    monkeypatch.setattr(RB, "move_path_nofollow", denied)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture is None and "could not capture" in problem
    scratch = next(repo.glob(".ddflow-put-back-*"))

    problems = RB._recover_captures(repo)

    assert any("incomplete" in message and str(scratch) in message for message in problems)
    assert scratch.is_dir()
    assert not (scratch / RB._CAPTURE_PAYLOAD / "code.py").exists()


def test_executable_restore_never_chmods_a_peer_replacement_after_publication(
    tmp_path, monkeypatch
):
    """Permissions are finished privately; no pathname stat/chmod follows publication."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "tool.sh").write_text("base executable\n")
    (repo / "tool.sh").chmod(0o755)
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "main adds executable")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync executable")
    (repo / "tool.sh").write_text("item executable\n")
    _run(repo, "add", "tool.sh")
    _run(repo, "commit", "-qm", "item changes executable")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_write = RB.write_file_exclusive
    victim = tmp_path / "peer-target"
    victim.write_text("peer bytes\n")
    victim.chmod(0o640)
    target = repo / "tool.sh"

    def peer_replaces_immediately_after_publish(path, *args, **kw):
        real_write(path, *args, **kw)
        if Path(path) == target:
            target.unlink()
            target.symlink_to(victim)

    monkeypatch.setattr(RB, "write_file_exclusive", peer_replaces_immediately_after_publish)

    problem = RB._put_back_one(repo, "tool.sh", result, False, start)

    assert problem == ""
    assert target.is_symlink() and victim.read_text() == "peer bytes\n"
    assert victim.stat().st_mode & 0o777 == 0o640


def test_put_back_restores_a_conflicted_path_of_the_merge(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok  # conflict

    paths, problems = RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))

    assert problems == [] and "code.py" in paths
    assert (repo / "code.py").read_text() == "main\n"
    assert _run(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_a_peer_deleting_conflict_stages_is_not_rewritten_as_head(tmp_path, monkeypatch):
    """Stage-0 absence is not ownership when the peer removed all conflict stages."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    start = _run(repo, "rev-parse", "HEAD")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    conflict = (repo / "code.py").read_bytes()
    assert b"<<<<<<<" in conflict
    real = W.git
    real_atomic_write = RB.RFS.atomic_write
    removed = False

    def delete_conflict_before_lock(path, *args, **kw):
        nonlocal removed
        if Path(path).name == "index.lock" and not removed:
            removed = True
            assert real(repo, "update-index", "--force-remove", "code.py").ok
        return real_atomic_write(path, *args, **kw)

    monkeypatch.setattr(RB.RFS, "atomic_write", delete_conflict_before_lock)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("code.py" in message for message in problems)
    assert _run(repo, "ls-files", "-s", "--", "code.py") == ""
    assert (repo / "code.py").read_bytes() == conflict
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_conflict_validation_uses_git_owner_execute_not_group_or_other_bits(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "code.py").chmod(0o654)

    _paths, problems = RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))

    assert problems == []
    assert (repo / "code.py").read_text() == "main\n"


def test_a_head_directory_is_not_restored_as_a_regular_file(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "swap").mkdir()
    (repo / "swap" / "x").write_text("base subtree\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "base directory")
    start = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "swap" / "x").unlink()
    (repo / "swap").rmdir()
    (repo / "swap").write_text("item file\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "directory to file")
    _run(repo, "checkout", "-q", "main")
    result = _run(repo, "rev-parse", "other")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "other").ok

    problem = RB._put_back_one(repo, "swap", result, False, start)

    assert "tree" in problem
    assert (repo / "swap").is_file()
    assert (repo / "swap").read_text() == "item file\n"
    assert G.run(repo, "ls-files", "-s", "--", "swap").out.startswith("100644")
    assert not G.run(repo, "ls-files", "--error-unmatch", "swap/x").ok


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


def _merge_staged_then_put_back(repo: Path):
    from ddflow.infra.worktree import _mergeroll as RB

    G.run(repo, "merge", "--no-ff", "--no-commit", "item")
    return RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))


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


def test_a_conflict_someone_resolved_meanwhile_is_left_for_a_person(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok  # conflict
    (repo / "code.py").write_text("resolved by another agent\n")

    _paths, problems = RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))

    assert any("code.py" in p for p in problems)
    assert (repo / "code.py").read_text() == "resolved by another agent\n"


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


def test_a_staged_resolution_by_another_agent_is_left_alone(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok  # conflict
    (repo / "code.py").write_text("resolved and staged by another agent\n")
    _run(repo, "add", "code.py")

    _paths, problems = RB._put_back(repo, "item", _run(repo, "rev-parse", "HEAD"))

    assert any("code.py" in p for p in problems)
    assert _run(repo, "show", ":code.py") == "resolved and staged by another agent"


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


def test_preplanted_private_index_symlink_is_never_followed_or_removed(tmp_path, monkeypatch):
    """A private-index collision must preserve both the planted path and its target."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    index = Path(_run(repo, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    candidate = index.with_name(f"{index.name}.ddflow-put-back")
    victim = tmp_path / "victim"
    victim.write_bytes(b"do not overwrite\n")
    candidate.symlink_to(victim)
    monkeypatch.setattr(RB.RFS, "unused_dir", lambda *_args, **_kw: candidate)

    problem = RB._restore_owned_index(repo, "code.py", result, False, (), start, True)

    assert problem
    assert candidate.is_symlink()
    assert victim.read_bytes() == b"do not overwrite\n"


@pytest.mark.parametrize("payload_kind", ["missing", "regular-file"])
def test_marked_capture_with_a_damaged_payload_is_named_and_retained(tmp_path, payload_kind):
    """Once the marker proves ownership, missing payload evidence is never silently skipped."""
    from ddflow.infra.worktree import _mergeroll as RB

    scratch = tmp_path / ".ddflow-put-back-damaged"
    scratch.mkdir()
    (scratch / RB._CAPTURE_MARKER).write_bytes(RB._CAPTURE_FORMAT)
    if payload_kind == "regular-file":
        (scratch / RB._CAPTURE_PAYLOAD).write_text("not a capture directory\n")

    problem = RB._recover_one_capture(tmp_path, scratch)

    assert "payload" in problem and "for a person" in problem
    assert scratch.is_dir()


def test_regular_symlink_representation_disappearance_is_a_named_problem(tmp_path, monkeypatch):
    """A read-race in core.symlinks=false cannot abort restoration of the other paths."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "setup.ps1").symlink_to("./base.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "main adds a symlink")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync the shared symlink")
    (repo / "setup.ps1").unlink()
    (repo / "setup.ps1").symlink_to("./item.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "item changes the symlink")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "config", "--bool", "core.symlinks", "false").ok
    _run(repo, "checkout", "-q", "item")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target = repo / "setup.ps1"
    captured = {}
    real_move = RB.move_path_nofollow
    real_read = Path.read_bytes
    real_open = os.open

    def note_capture(source, destination):
        real_move(source, destination)
        if Path(source) == target:
            captured["path"] = Path(destination)

    def disappear_at_path_read(file):
        if file == captured.get("path"):
            file.unlink()
        return real_read(file)

    def disappear_at_fd_open(file, flags, *args, **kwargs):
        saved = captured.get("path")
        if (
            saved is not None
            and kwargs.get("dir_fd") is not None
            and Path(file).name == saved.name
            and saved.exists()
        ):
            saved.unlink()
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(RB, "move_path_nofollow", note_capture)
    monkeypatch.setattr(Path, "read_bytes", disappear_at_path_read)
    monkeypatch.setattr(os, "open", disappear_at_fd_open)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("setup.ps1" in problem and "for a person" in problem for problem in problems)
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "new.py").exists()


def test_capture_descriptor_close_error_cannot_delete_captured_peer_bytes(tmp_path, monkeypatch):
    """A close error after rename must not turn a successful capture into data loss."""
    from ddflow.adapters import fs as adapter
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target = repo / "code.py"
    real_is_merge_output = RB._is_merge_output

    def replace_after_validation(tree, path, outcome, conflicted, start="HEAD"):
        valid = real_is_merge_output(tree, path, outcome, conflicted, start)
        if valid and path == "code.py":
            target.write_text("unique peer bytes across close failure\n")
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", replace_after_validation)
    real_rename = adapter.os.rename
    real_close = adapter.os.close
    renamed = False
    failed = False

    def observed_rename(*args, **kwargs):
        nonlocal renamed
        real_rename(*args, **kwargs)
        renamed = True

    def close_after_capture(fd):
        nonlocal failed
        if renamed and not failed:
            failed = True
            real_close(fd)
            raise OSError("injected close failure after capture")
        real_close(fd)

    monkeypatch.setattr(adapter.os, "rename", observed_rename)
    monkeypatch.setattr(adapter.os, "close", close_after_capture)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert failed, "the post-rename close fault was never exercised"
    assert problem
    assert target.read_text() == "unique peer bytes across close failure\n"
    assert list(repo.glob(".ddflow-put-back-*")) == []


def test_conflicted_path_disappearing_before_mode_stat_is_a_named_problem(tmp_path, monkeypatch):
    """A conflicted path deletion must not abort protection of the merge's remaining paths."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    start = _run(repo, "rev-parse", "HEAD")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target = repo / "code.py"
    real_git = W.git
    removed = False

    def remove_before_mode_stat(where, *args, **kwargs):
        nonlocal removed
        if args[:3] == ("config", "--type=bool", "core.fileMode") and not removed:
            removed = True
            target.unlink()
        return real_git(where, *args, **kwargs)

    monkeypatch.setattr(W, "git", remove_before_mode_stat)

    _paths, problems = RB._put_back(repo, "item", start)

    assert removed, "the config-to-stat race was never exercised"
    assert any("code.py" in problem and "for a person" in problem for problem in problems)
    assert not (repo / "new.py").exists()
