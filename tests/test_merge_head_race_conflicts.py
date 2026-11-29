"""Conflicted blobs, conflict modes and stages, and entry-kind restoration regressions."""

from __future__ import annotations

from test_merge_head_race import G, W, _repo, _run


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


def test_conflict_validation_uses_git_owner_execute_not_group_or_other_bits(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok  # conflict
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
