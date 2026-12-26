"""Peer merges and squashes interleaved with retries must never be reset or aborted."""

from __future__ import annotations

import pytest
from test_merge_head_race import (
    _JOINED,
    RACE,
    G,
    M,
    W,
    _join,
    _racing_git,
    _repo,
    _run,
    _stage_attempt,
)

from ddflow.config import Config
from ddflow.infra.worktree import _merge_provenance as MP
from ddflow.infra.worktree import _mergeattempt as MA


def test_a_peer_merge_opened_after_put_back_is_never_aborted(tmp_path, monkeypatch):
    """A clean own put-back does not make a subsequently opened peer merge ours to abort."""
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "other work")
    _run(repo, "checkout", "-q", "main")
    original = W.git
    racing = _racing_git(repo, races=1)
    aborts = []

    def git(where, *args, **kw):
        if args[:2] == ("merge", "--abort"):
            aborts.append(args)
            return original(where, *args, **kw)
        return racing(where, *args, **kw)

    real_release = MP._release_lock_file

    def peer_after_owned_drop(location):
        real_release(location)
        if location.name != "index.lock":
            return
        assert original(repo, "merge", "--no-ff", "--no-commit", "other").ok
        (repo / "other.txt").write_text("peer's staged resolution\n")
        assert G.run(repo, "add", "other.txt").ok

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(MP, "_release_lock_file", peer_after_owned_drop)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert (repo / "other.txt").read_text() == "peer's staged resolution\n"
    assert _run(repo, "show", ":other.txt") == "peer's staged resolution"
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "other")
    assert aborts == []
    assert not r.ok and "another merge" in r.err, r.err


def test_a_second_lost_race_also_protects_a_restaged_peer_path(tmp_path, monkeypatch):
    """The single retry needs the same put-back protection as the first attempt."""
    repo = _repo(tmp_path)
    original = W.git
    attempts = 0
    aborts = []

    def git(where, *args, **kw):
        nonlocal attempts
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            attempts += 1
            staged = _stage_attempt(original, where, args)
            assert staged.ok, staged.err
            if attempts == 2:
                (repo / "code.py").write_text("peer's second-race replacement\n")
                assert G.run(repo, "add", "code.py").ok
            return G.GitResult(128, "", RACE)
        if args[:2] == ("merge", "--abort"):
            aborts.append(args)
        return original(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert (repo / "code.py").read_text() == "peer's second-race replacement\n"
    assert _run(repo, "show", ":code.py") == "peer's second-race replacement"
    assert aborts == []
    assert not r.ok and "code.py" in r.err, r.err


def test_a_peer_merge_opened_just_before_retry_is_never_aborted(tmp_path, monkeypatch):
    """The already-open merge after the final probe is not this retry's to abort."""
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "other work")
    _run(repo, "checkout", "-q", "main")
    original = W.git
    racing = _racing_git(repo, races=1)
    real_head = M.head_sha
    heads = 0
    aborts = []

    def git(where, *args, **kw):
        if args[:2] == ("merge", "--abort"):
            aborts.append(args)
            return original(where, *args, **kw)
        return racing(where, *args, **kw)

    def head(where):
        nonlocal heads
        heads += 1
        sha = real_head(where)
        if heads == 2:  # after the no-merge probe, immediately before the retry
            assert original(repo, "merge", "--no-ff", "--no-commit", "other").ok
            (repo / "other.txt").write_text("peer's pre-retry resolution\n")
            assert G.run(repo, "add", "other.txt").ok
        return sha

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(M, "head_sha", head)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert (repo / "other.txt").read_text() == "peer's pre-retry resolution\n"
    assert _run(repo, "show", ":other.txt") == "peer's pre-retry resolution"
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "other")
    assert aborts == []
    assert not r.ok and "another merge" in r.err.casefold(), r.err


def test_a_same_source_merge_opened_just_before_retry_is_never_aborted(tmp_path, monkeypatch):
    """Git's already-open refusal is not ownership evidence, even for the same branch SHA."""
    repo = _repo(tmp_path)
    original = W.git
    racing = _racing_git(repo, races=1)
    real_head = M.head_sha
    heads = 0
    aborts = []

    def git(where, *args, **kw):
        if args[:2] == ("merge", "--abort"):
            aborts.append(args)
            return original(where, *args, **kw)
        return racing(where, *args, **kw)

    def head(where):
        nonlocal heads
        heads += 1
        sha = real_head(where)
        if heads == 2:
            assert original(repo, "merge", "--no-ff", "--no-commit", "item").ok
            (repo / "code.py").write_text("peer's same-source retry resolution\n")
            assert G.run(repo, "add", "code.py").ok
        return sha

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(M, "head_sha", head)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert (repo / "code.py").read_text() == "peer's same-source retry resolution\n"
    assert _run(repo, "show", ":code.py") == "peer's same-source retry resolution"
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "item")
    assert aborts == []
    assert not r.ok and "another merge" in r.err.casefold(), r.err


@pytest.mark.parametrize("resolve_all", [False, True])
def test_a_conflicting_peer_squash_before_retry_is_never_reset(tmp_path, monkeypatch, resolve_all):
    """A peer squash has no MERGE_HEAD; its staged resolutions are still not ours."""
    repo = _repo(tmp_path)
    (repo / "peer.txt").write_text("base peer\n")
    _run(repo, "add", "peer.txt")
    _run(repo, "commit", "-qm", "shared peer file")
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "peer.txt").write_text("other peer\n")
    (repo / "shard.jsonl").write_text("other shard\n")
    _run(repo, "commit", "-qam", "other work")
    _run(repo, "checkout", "-q", "main")
    (repo / "peer.txt").write_text("main peer\n")
    (repo / "shard.jsonl").write_text("main shard\n")
    _run(repo, "commit", "-qam", "main work")
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    original = W.git
    real_head = M.head_sha
    retries = []

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            retries.append(args)
        return original(where, *args, **kw)

    def head(where):
        sha = real_head(where)
        conflict = original(repo, "merge", "--squash", "other")
        assert not conflict.ok
        (repo / "peer.txt").write_text("peer's squash resolution\n")
        assert G.run(repo, "add", "peer.txt", *(["shard.jsonl"] if resolve_all else [])).ok
        assert G.unmerged(repo) == ([] if resolve_all else ["shard.jsonl"])
        assert M.merging(repo) is not resolve_all
        return sha

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(M, "head_sha", head)

    r, _again, _protected, _provenance = M._after_lost_race(
        repo,
        ["merge", "--no-ff", "-m", "retry", "item"],
        Config(),
        G.GitResult(128, "", RACE),
        False,
        "item",
        start,
        _JOINED[repo],
    )

    assert (repo / "peer.txt").read_text() == "peer's squash resolution\n", r.err
    assert _run(repo, "show", ":peer.txt") == "peer's squash resolution"
    assert _run(repo, "diff", "--name-only", "--diff-filter=U") == (
        "" if resolve_all else "shard.jsonl"
    )
    assert retries == []
    assert not r.ok and "another merge" in r.err.casefold(), r.err


def test_a_peer_squash_after_the_final_snapshot_is_never_reset(tmp_path, monkeypatch):
    """Check-and-use is not atomic: a failed retry still has no right to global reset."""
    repo = _repo(tmp_path)
    (repo / "peer.txt").write_text("base peer\n")
    _run(repo, "add", "peer.txt")
    _run(repo, "commit", "-qm", "shared peer file")
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "peer.txt").write_text("other peer\n")
    (repo / "shard.jsonl").write_text("other shard\n")
    _run(repo, "commit", "-qam", "other work")
    _run(repo, "checkout", "-q", "main")
    (repo / "peer.txt").write_text("main peer\n")
    (repo / "shard.jsonl").write_text("main shard\n")
    _run(repo, "commit", "-qam", "main work")
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    original = W.git
    real_retry = MA._merge_retrying_stash
    destructive = []

    def git(where, *args, **kw):
        if args[:2] in (("merge", "--abort"), ("reset", "--merge")):
            destructive.append(args)
        return original(where, *args, **kw)

    def retry(tree, args, cfg):
        # This is strictly after the final status comparison and before the real retry.
        conflict = original(repo, "merge", "--squash", "other")
        assert not conflict.ok
        (repo / "peer.txt").write_text("late peer resolution\n")
        assert G.run(repo, "add", "peer.txt").ok  # shard stays unresolved
        return real_retry(tree, args, cfg)

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(MA, "_merge_retrying_stash", retry)

    r, start, protected, provenance = M._after_lost_race(
        repo,
        ["merge", "--no-ff", "-m", "retry", "item"],
        Config(),
        G.GitResult(128, "", RACE),
        False,
        "item",
        start,
        _JOINED[repo],
    )
    finished = M._finish_failed_merge(repo, "item", r, False, start, protected, provenance)
    if finished is not None:
        r = finished

    assert (repo / "peer.txt").read_text() == "late peer resolution\n", r.err
    assert _run(repo, "show", ":peer.txt") == "late peer resolution"
    assert _run(repo, "diff", "--name-only", "--diff-filter=U") == "shard.jsonl"
    assert destructive == []
    assert not r.ok and "another merge" in r.err.casefold(), r.err


def test_unchanged_peer_output_after_the_final_snapshot_is_left_untouched(tmp_path, monkeypatch):
    """A retry refused over same-source peer output did not create that output."""
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    original = W.git
    real_retry = MA._merge_retrying_stash

    def retry(tree, args, cfg):
        assert original(repo, "merge", "--no-ff", "--no-commit", "item").ok
        return real_retry(tree, args, cfg)

    monkeypatch.setattr(MA, "_merge_retrying_stash", retry)

    r, start, protected, provenance = M._after_lost_race(
        repo,
        ["merge", "--no-ff", "-m", "retry", "item"],
        Config(),
        G.GitResult(128, "", RACE),
        False,
        "item",
        start,
        _JOINED[repo],
    )
    finished = M._finish_failed_merge(repo, "item", r, False, start, protected, provenance)
    if finished is not None:
        r = finished

    assert (repo / "code.py").read_text() == "item\n"
    assert _run(repo, "show", ":code.py") == "item"
    assert (repo / "new.py").read_text() == "added by the item\n"
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "item")
    assert not r.ok and "not this retry's" in r.err.casefold(), r.err


def test_a_peer_merge_after_a_clean_second_put_back_is_not_reported_clean(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "other work")
    _run(repo, "checkout", "-q", "main")
    original = W.git
    drops = 0

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            assert _stage_attempt(original, where, args).ok
            return G.GitResult(128, "", RACE)
        return original(where, *args, **kw)

    real_release = MP._release_lock_file

    def peer_after_second_drop(location):
        nonlocal drops
        real_release(location)
        drops += location.name == "index.lock"
        if drops == 2:
            assert original(repo, "merge", "--no-ff", "--no-commit", "other").ok

    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(MP, "_release_lock_file", peer_after_second_drop)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok and "another merge" in r.err.casefold(), r.err
    assert "is as it was" not in r.err
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "other")
    assert (repo / "other.txt").read_text() == "other\n"


def test_a_lost_race_result_never_claims_a_same_sha_peer_merge(tmp_path):
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "code.py").write_text("peer's same-branch resolution\n")
    _run(repo, "add", "code.py")
    lost = G.GitResult(128, "", RACE)

    r = M._finish_failed_merge(repo, "item", lost, False, start, False, None)

    assert not r.ok and "another merge" in r.err.casefold(), r.err
    assert (repo / "code.py").read_text() == "peer's same-branch resolution\n"
    assert _run(repo, "show", ":code.py") == "peer's same-branch resolution"
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "item")


def test_no_retry_while_another_merge_is_open(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "other work")
    _run(repo, "checkout", "-q", "main")
    racing = _racing_git(repo, races=1)
    calls = {"merges": 0}

    def git(where, *args, **kw):
        if args[:1] == ("merge",) and args[1:2] not in (("--abort",), ("--quit",)):
            calls["merges"] += 1
        return racing(where, *args, **kw)

    real_release = MP._release_lock_file

    def peer_after_owned_drop(location):
        real_release(location)
        if location.name == "index.lock":
            assert W.git.__wrapped__(repo, "merge", "--no-ff", "--no-commit", "other").ok

    git.__wrapped__ = W.git
    monkeypatch.setattr(W, "git", git)
    monkeypatch.setattr(MP, "_release_lock_file", peer_after_owned_drop)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok
    assert calls["merges"] == 1, "retried over another agent's open merge"
