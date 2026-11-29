"""Native file modes, symlink representations, umasks, and Git path filters."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_merge_head_race import G, W, _repo, _run, _slow_git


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
    if os.name == "nt":
        pytest.skip("a NAME_MAX-boundary leaf exceeds default Windows path limits")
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
    if os.name == "nt":
        pytest.skip("POSIX directory mode and umask semantics are required")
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
    if os.name == "nt":
        pytest.skip("POSIX executable mode and umask semantics are required")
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
