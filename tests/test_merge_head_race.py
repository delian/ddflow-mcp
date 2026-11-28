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

from pathlib import Path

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
