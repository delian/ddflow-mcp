"""Index ownership, immutable HEAD, and unreadable-listing merge put-back regressions."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_merge_head_race import G, W, _repo, _run, _slow_git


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


def test_directory_prefix_entries_are_not_exact_path_ownership(tmp_path, monkeypatch):
    """A literal pathspec also matches a directory's children; index ownership needs an exact name."""
    from ddflow.infra.worktree import _mergeroll as RB

    blob = "a" * 40
    other = "b" * 40
    listing = b"".join(
        (
            f"100644 {blob} 0\tpkg/peer.txt\0".encode(),
            f"100644 {other} 2\tpkg/conflict.txt\0".encode(),
        )
    )
    monkeypatch.setattr(W, "git", lambda *_args, **_kw: G.GitResult(0, "", "", out_bytes=listing))

    assert RB._staged_entry(tmp_path, "pkg") == ("", "")
    assert RB._unmerged_entries(tmp_path, "pkg") == ()
    assert RB._staged_entry(tmp_path, "pkg/peer.txt") == ("100644", blob)
    assert RB._unmerged_entries(tmp_path, "pkg/conflict.txt") == (("100644", other, "2"),)


@pytest.mark.parametrize("path", ["docs/café.md", "odd\nname.py"])
def test_unusual_exact_index_names_are_not_confirmed_absent(tmp_path, path):
    """Git's quoted non-NUL rendering must never be compared with the original path."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("unusual peer path\n")
    _run(repo, "add", "--", path)
    blob = _run(repo, "hash-object", "--", path)

    assert RB._staged_entry(repo, path) == ("100644", blob)


def test_unusual_unmerged_names_round_trip_as_nul_delimited_bytes(tmp_path, monkeypatch):
    """Stage metadata and exact names parse from NUL records, not quoted/line-split text."""
    from ddflow.infra.worktree import _mergeroll as RB

    blob = "c" * 40
    path = "docs/café\nconflict.md"
    payload = f"100644 {blob} 2\t".encode() + path.encode() + b"\0"

    def listed(*_args, z=False, **_kw):
        assert z
        return G.GitResult(0, "", "", out_bytes=payload)

    monkeypatch.setattr(W, "git", listed)

    assert RB._unmerged_entries(tmp_path, path) == (("100644", blob, "2"),)


def test_a_restarted_same_commit_merge_head_is_not_mistaken_for_our_own(tmp_path, monkeypatch):
    """The same source commit does not prove ownership across an atomic marker replacement."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    original = RB._own_paths
    restarted = []

    def peer_restarts_same_merge(tree, old_head, result):
        own = original(tree, old_head, result)
        if not restarted:
            _run(repo, "merge", "--quit")
            assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
            restarted.append(_run(repo, "rev-parse", "MERGE_HEAD"))
        return own

    monkeypatch.setattr(RB, "_own_paths", peer_restarts_same_merge)

    _paths, problems = RB._put_back(repo, "item", start)

    assert restarted
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert any("another merge" in problem for problem in problems)
    assert _run(repo, "show", ":code.py") == "item"
    assert (repo / "code.py").read_text() == "item\n"
