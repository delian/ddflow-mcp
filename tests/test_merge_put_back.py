"""Focused put-back protection probes for merge output and concurrent path changes."""

from __future__ import annotations

from test_merge_head_race import (
    G,
    W,
    _merge_staged_then_put_back,
    _repo,
    _run,
)


def test_a_directory_rename_target_is_known_as_the_merges(tmp_path):
    """HEAD renamed old/ to new/ and the branch added old/added.py: git stages
    new/added.py, which no file-rename pair names. It is the merge's, and is put back."""
    repo = tmp_path / "proj"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "T")
    (repo / "old").mkdir()
    (repo / "old" / "a.py").write_text("a\n")
    (repo / "old" / "b.py").write_text("b\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "init")
    _run(repo, "checkout", "-q", "-b", "item")
    (repo / "old" / "added.py").write_text("added\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "item adds old/added.py")
    _run(repo, "checkout", "-q", "main")
    _run(repo, "mv", "old", "new")
    _run(repo, "commit", "-qm", "main renames old/ to new/")

    paths, problems = _merge_staged_then_put_back(repo)

    assert problems == [] and "new/added.py" in paths
    assert not (repo / "new" / "added.py").exists()
    assert _run(repo, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_wildcard_file_name_is_put_back_literally(tmp_path):
    """A branch file literally named 'pkg*' must not match another agent's staged 'pkg-one'."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    (repo / "pkg*").write_text("star\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "literal star name")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "pkg-one").write_text("theirs\n")
    _run(repo, "add", "pkg-one")

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert (repo / "pkg-one").read_text() == "theirs\n"
    assert _run(repo, "diff", "--cached", "--name-only") == "pkg-one"


def test_a_conflict_without_a_final_newline_is_recognised(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_bytes(b"main")  # no final newline on either side
    _run(repo, "commit", "-qam", "main edit")
    _run(repo, "checkout", "-q", "item")
    (repo / "code.py").write_bytes(b"item")
    _run(repo, "commit", "-qam", "item edit, no newline")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert (repo / "code.py").read_bytes() == b"main"


def test_a_mode_another_agent_restaged_is_left_for_a_person(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "new.py").chmod(0o755)
    _run(repo, "add", "new.py")

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("new.py" in p for p in problems)
    assert (repo / "new.py").exists()


def test_a_failed_head_lookup_never_turns_into_a_deletion(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    real = W.git

    def git(where, *args, **kw):
        if args[:1] == ("ls-tree",) and args[1:2] in (("HEAD",), (start,)):
            return G.GitResult(-1, "", "git timed out", unavailable=True)
        if args[:2] == ("cat-file", "-e"):
            return G.GitResult(-1, "", "git timed out", unavailable=True)
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("code.py" in p for p in problems)
    assert (repo / "code.py").exists(), "a tracked file was deleted on a failed lookup"


def test_a_merge_head_that_is_not_this_merges_is_never_dropped(tmp_path):
    """Another agent's merge (of another branch) started meanwhile: its MERGE_HEAD stays."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "other work")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "other").ok  # someone else's

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert _run(repo, "diff", "--cached", "--name-only") == "other.txt", "the peer's merge lost"
    assert (repo / "other.txt").read_text() == "other\n"


def test_a_conflict_whose_mode_someone_changed_is_left_for_a_person(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")
    start = _run(repo, "rev-parse", "HEAD")
    assert not G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok  # conflict
    (repo / "code.py").chmod(0o755)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("code.py" in p for p in problems)


def test_an_unreadable_merge_head_is_a_problem_not_a_clean_put_back(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    real = W.git

    def git(where, *args, **kw):
        if args[-1:] == ("MERGE_HEAD",):
            return G.GitResult(-1, "", "git timed out", unavailable=True)
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", git)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("MERGE_HEAD" in p for p in problems)


def test_a_deletion_the_winner_made_too_is_put_back_cleanly(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    _run(repo, "rm", "-q", "shard.jsonl")
    _run(repo, "commit", "-qm", "item deletes the shard")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    # the race winner deletes it too: HEAD moves to a commit without it
    tree = _run(repo, "write-tree")
    winner = _run(repo, "commit-tree", tree, "-p", start, "-m", "winner")
    _run(repo, "update-ref", "refs/heads/main", winner)

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok, "own MERGE_HEAD kept"


def test_a_merge_file_whose_index_entry_was_dropped_is_reported(tmp_path):
    """A failed abort (or a hand restore) dropped the index entry of a file the merge added,
    leaving the file on disk: never counted as put back."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    _run(repo, "rm", "-q", "--cached", "new.py")

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("new.py" in p for p in problems)
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_a_symlink_left_on_disk_is_judged_as_a_link_not_its_target(tmp_path):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    (repo / "link").symlink_to("code.py")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", "item adds a link")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    _run(repo, "rm", "-q", "--cached", "link")

    assert RB._disk_blob(repo, "link") == _run(repo, "rev-parse", "item:link")
    _paths, problems = RB._put_back(repo, "item", start)
    assert any("link" in p for p in problems)


def test_a_symlink_to_a_non_utf8_name_hashes_as_raw_bytes(tmp_path):
    import os

    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    os.symlink(b"caf\xe9.py", os.fsencode(repo / "link"))
    _run(repo, "add", "link")

    assert RB._disk_blob(repo, "link") == _run(repo, "rev-parse", ":link")
