"""No-follow path capture, exclusive restoration, and late peer replacement probes."""

from __future__ import annotations

import os
from pathlib import Path

from test_merge_head_race import RACE, G, M, W, _repo, _run

from ddflow.config import Config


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
