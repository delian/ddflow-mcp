"""B-merge-overwrites-ignored-file-in-primary: git merges over a file it ignores and says nothing, so landing
a branch could replace the only copy of a local file in the operator's own checkout."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_sync_command import ME, _git, _land
from test_sync_ignored_files import MINE, _base_adds, _ignoring, _put

from ddflow.api.lifecycle.sync import sync
from ddflow.config import Config
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _inway as WAY
from ddflow.services import branchsync as BS


def _merge(repo, wt, strategy="no-ff"):
    cfg = Config.load(repo)
    cfg.worktree.merge_strategy = strategy
    base = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return W.merge(
        repo, cfg, W.Worktree(item="T1", path=wt, branch="ddflow/T1", base=base), message="m"
    )


def _state(repo: Path) -> tuple[str, str, bool]:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all"),
        (repo / ".git/MERGE_HEAD").exists(),
    )


@pytest.mark.parametrize("strategy", ["no-ff", "squash", "ff-only"])
@pytest.mark.parametrize(
    ("mine", "added"),
    [("local.txt", "local.txt"), ("local/deep/a.txt", "local"), ("local", "local/a.txt")],
    ids=["at the path", "below it", "above it"],
)
def test_a_merge_that_would_replace_an_ignored_file_is_refused_untouched(
    repo, mine, added, strategy
):
    wt = _ignoring(repo)
    _base_adds(wt, added, "the branch's\n")
    at = _put(repo, mine)
    before = _state(repo)
    r = _merge(repo, wt, strategy)
    assert at.read_text() == MINE and _state(repo) == before
    assert not r.ok and not r.attempted
    assert mine in r.err and "ignore" in r.err and "moves and deletes nothing" in r.err


@pytest.mark.parametrize("how", ["merge", "sync"])
def test_looking_at_a_local_file_does_not_store_it_in_git(repo, how):
    """It may hold a secret: not even an object nothing points at may have its text."""
    wt = _ignoring(repo)
    here, there = (repo, wt) if how == "merge" else (wt, repo)
    _base_adds(there, "local.txt", "another text\n")
    at = _put(here, "local.txt")
    said = _merge(repo, wt).err if how == "merge" else sync(repo, item="T1", agent=ME).reason
    assert "local.txt" in said and at.read_text() == MINE
    oid = _git(repo, "hash-object", "local.txt" if how == "merge" else str(at))
    assert oid not in _git(repo, "cat-file", "--batch-all-objects", "--batch-check")


def test_an_ignored_link_stays(repo, tmp_path):
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", "the branch's\n")
    (tmp_path / "elsewhere").write_text(MINE)
    (repo / "local.txt").symlink_to(tmp_path / "elsewhere")
    assert not _merge(repo, wt).ok
    assert (repo / "local.txt").is_symlink() and (tmp_path / "elsewhere").read_text() == MINE


def test_ignored_files_that_lose_nothing_do_not_stop_a_merge(repo):
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", "the branch's\n")
    (repo / "local.txt").write_text("the branch's\n")
    other = _put(repo, "local-other.txt")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert other.read_text() == MINE


def _untracked_here_kept_there(repo) -> Path:
    """Both sides know local.txt; then one stops tracking it and keeps its own copy."""
    (repo / "local.txt").write_text("for everybody\n")
    _git(repo, "add", "local.txt")
    _git(repo, "commit", "-qm", "local.txt for everybody")
    return _ignoring(repo)


def test_a_file_this_side_stopped_tracking_does_not_come_back(repo):
    """The branch has the old file and did not touch it: a merge writes nothing there."""
    wt = _untracked_here_kept_there(repo)
    _git(repo, "rm", "-q", "--cached", "local.txt")
    _git(repo, "commit", "-qm", "local.txt is everybody's own")
    (repo / "local.txt").write_text(MINE)
    _land(wt, "src/a.py")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert (repo / "local.txt").read_text() == MINE


def test_neither_does_it_in_a_sync(repo):
    wt = _untracked_here_kept_there(repo)
    _git(wt, "rm", "-q", "--cached", "local.txt")
    _git(wt, "commit", "-qm", "local.txt is everybody's own")
    (wt / "local.txt").write_text(MINE)
    _land(repo, "src/a.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "merged", out.reason
    assert (wt / "local.txt").read_text() == MINE


def _renamed_folder(repo, how: str) -> tuple[Path, Path]:
    """One side renamed `old` to `local`, the other added `old/x.txt`: git writes `local/x.txt`, a path
    that neither side's own changes name. An ignored file is there."""
    for n in range(4):
        _put(repo, f"old/f{n}.txt").write_text(f"file {n}\n" * 5)
    _git(repo, "add", "old")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    here, there = (repo, wt) if how == "merge" else (wt, repo)
    _git(here, "mv", "old", "local")
    _git(here, "commit", "-qm", "renamed")
    _land(there, "old/x.txt")
    return wt, _put(here, "local/x.txt")


@pytest.mark.parametrize("how", ["merge", "sync"])
def test_a_file_that_follows_a_renamed_folder_onto_an_ignored_one_is_refused(repo, how):
    wt, at = _renamed_folder(repo, how)
    said = _merge(repo, wt).err if how == "merge" else sync(repo, item="T1", agent=ME).reason
    assert at.exists() and at.read_text() == MINE and "local/x.txt" in said, said


@pytest.mark.parametrize("git_asks", [True, False], ids=["a conflict", "merged"])
def test_keep_local_sets_such_a_file_aside(repo, git_asks):
    """git by default stops to ask about the path; then the file is put back. When it is told to follow
    the rename, the file is in the folder the answer names."""
    _wt, at = _renamed_folder(repo, "sync")
    _git(repo, "config", "merge.directoryRenames", "conflict" if git_asks else "true")
    out = sync(repo, item="T1", agent=ME, keep_local=True)
    if git_asks:
        assert out.data["status"] == "conflict" and at.read_text() == MINE, out.reason
        return
    assert out.data["status"] == "merged" and at.read_text() != MINE, out.reason
    assert (Path(out.data["kept_copy"]) / "files/local/x.txt").read_text() == MINE


def _git_answers(monkeypatch, code: int, err: str) -> None:
    """Every trial merge ends this way; all else is git's own."""
    real = WAY.G.run

    def run(at, *args, **kw):
        return WAY.G.GitResult(code, "", err) if args[0] == "merge-tree" else real(at, *args, **kw)

    monkeypatch.setattr(WAY.G, "run", run)


@pytest.mark.parametrize("how", ["merge", "sync"])
def test_a_git_without_a_trial_merge_still_names_what_the_branch_wrote(repo, how, monkeypatch):
    _git_answers(monkeypatch, 129, "usage: git merge-tree")
    wt = _ignoring(repo)
    here, there = (repo, wt) if how == "merge" else (wt, repo)
    _base_adds(there, "local.txt")
    at = _put(here, "local.txt")
    said = _merge(repo, wt).err if how == "merge" else sync(repo, item="T1", agent=ME).reason
    assert "local.txt" in said and at.read_text() == MINE


@pytest.mark.parametrize("renamed_by", ["this side", "the branch"])
def test_such_a_git_is_followed_through_a_renamed_folder(repo, renamed_by, monkeypatch):
    for n in range(4):
        _put(repo, f"old/sub/f{n}.txt").write_text(f"file {n}\n" * 5)
    _git(repo, "add", "old")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    mover, adder = (repo, wt) if renamed_by == "this side" else (wt, repo)
    _git(mover, "mv", "old", "local")
    _git(mover, "commit", "-qm", "renamed")
    _land(adder, "old/sub/x.txt")
    at = _put(repo, "local/sub/x.txt")
    _git(repo, "config", "merge.directoryRenames", "true")
    _git_answers(monkeypatch, 129, "usage: git merge-tree")
    r = _merge(repo, wt)
    assert at.exists() and at.read_text() == MINE
    assert not r.attempted and "local/sub/x.txt" in r.err


def _renamed_here_changed_there(repo) -> Path:
    """This side renamed `old/a.txt`, the branch changed it: git writes the new name only."""
    _put(repo, "old/a.txt").write_text("one\n" * 9)
    (repo / ".gitignore").write_text("local*\nold\n")
    _git(repo, "add", "-f", "old", ".gitignore")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    (repo / ".gitignore").write_text("local*\nold\n")
    _git(repo, "mv", "old", "new")
    _git(repo, "commit", "-qam", "renamed")
    (wt / "old/a.txt").write_text("one\n" * 9 + "two\n")
    _git(wt, "commit", "-qam", "changed")
    return wt


def test_a_file_at_a_name_this_side_gave_up_does_not_stop_a_merge(repo):
    wt = _renamed_here_changed_there(repo)
    at = _put(repo, "old/a.txt")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert at.read_text() == MINE and "two" in (repo / "new/a.txt").read_text()


def _sync_by_rebase(repo, monkeypatch, **how):
    real = BS.sync
    monkeypatch.setattr(BS, "sync", lambda *a, **kw: real(*a, **{**kw, "strategy": "rebase"}))
    return sync(repo, item="T1", agent=ME, **how)


def test_a_rebase_does_bring_an_old_file_back_so_it_is_refused(repo, monkeypatch):
    """It starts from the base's own files, the ones this side stopped tracking included."""
    wt = _untracked_here_kept_there(repo)
    _git(wt, "rm", "-q", "--cached", "local.txt")
    _git(wt, "commit", "-qm", "local.txt is everybody's own")
    (wt / "local.txt").write_text(MINE)
    _land(repo, "src/a.py")
    out = _sync_by_rebase(repo, monkeypatch)
    assert (wt / "local.txt").exists() and (wt / "local.txt").read_text() == MINE
    assert out.data["status"] == "refused" and "local.txt" in out.reason


def test_a_large_local_file_is_not_read_into_memory(repo, monkeypatch):
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", "the branch's\n")
    _put(repo, "local.txt")
    monkeypatch.setattr(WAY.Path, "read_bytes", lambda _s: pytest.fail("read into memory"))
    assert WAY.lost_to(repo, "ddflow/T1") == ["local.txt"]


def test_a_folder_that_cannot_be_read_stops_the_merge_with_its_name(repo):
    wt = _ignoring(repo)
    _base_adds(wt, "local", "the branch's\n")
    at = _put(repo, "local/shut/a.txt")
    at.parent.chmod(0)
    try:
        r = _merge(repo, wt)
    finally:
        at.parent.chmod(0o755)
    # root reads it all the same, and then the file in it is named
    assert not r.ok and not r.attempted and "local/shut" in r.err
    assert at.read_text() == MINE


def test_a_link_to_a_folder_is_one_entry_and_not_followed(repo, tmp_path):
    wt = _ignoring(repo)
    _base_adds(wt, "local", "the branch's\n")
    _put(tmp_path, "elsewhere/.git/HEAD")
    (repo / "local").mkdir()
    (repo / "local/link").symlink_to(tmp_path / "elsewhere")
    (repo / "local/round").symlink_to(repo / "local")
    assert WAY.lost_to(repo, "ddflow/T1") == ["local/link", "local/round"]


@pytest.mark.parametrize("name", ["local.txt", "local.txt\n", "\n"])
@pytest.mark.parametrize("keep_local", [False, True])
def test_a_rebase_replays_a_file_that_a_later_commit_takes_back(
    repo, keep_local, name, monkeypatch
):
    """Neither end has local.txt, a commit on the way does."""
    wt = _ignoring(repo)
    _land(wt, "src/before.py")
    _base_adds(wt, name, "for a moment\n")
    _land(wt, "src/after.py")
    _git(wt, "rm", "-q", name)
    _git(wt, "commit", "-qm", "taken back")
    at = _put(wt, name)
    _land(repo, "src/a.py")
    out = _sync_by_rebase(repo, monkeypatch, keep_local=keep_local)
    if keep_local and out.data["status"] == "rebased":
        at = at if at.exists() else Path(out.data["kept_copy"]) / "files" / name
    else:
        assert out.data["status"] == "refused" and name in out.reason
    assert at.exists() and at.read_text() == MINE


@pytest.mark.parametrize(("old", "new"), [("b", "local/b"), ("local/b", "b"), ("b/c", "local/c")])
@pytest.mark.parametrize("how", ["merge", "rebase"])
def test_a_folder_moved_deeper_or_higher_is_followed_too(repo, old, new, how, monkeypatch):
    for n in range(4):
        _base_adds(repo, f"{old}/f{n}.txt", f"file {n}\n" * 5)
    wt = _ignoring(repo)
    (repo / ".gitignore").write_text("local*\nx.txt\n")
    _git(repo, "commit", "-qam", "ignore x.txt")
    here, there = (repo, wt) if how == "merge" else (wt, repo)
    (here / new).parent.mkdir(exist_ok=True)
    _git(here, "mv", old, new)
    _git(here, "commit", "-qm", "moved")
    _base_adds(there, f"{old}/x.txt")
    _put(here, f"{new}/x.txt")
    _git_answers(monkeypatch, 129, "usage: git merge-tree")
    rev = "ddflow/T1" if how == "merge" else _git(repo, "rev-parse", "HEAD")
    assert f"{new}/x.txt" in WAY.lost_to(here, rev, rebase=how == "rebase")


def test_a_file_renamed_alone_is_found_by_its_new_name(repo, monkeypatch):
    _base_adds(repo, "a/f.txt", "one\n" * 9)
    wt = _ignoring(repo)
    (wt / "local").mkdir()
    _git(wt, "mv", "a/f.txt", "local/g.txt")
    _git(wt, "commit", "-qm", "renamed")
    _put(repo, "local/g.txt")
    _git_answers(monkeypatch, 129, "usage: git merge-tree")
    assert WAY.lost_to(repo, "ddflow/T1") == ["local/g.txt"]


@pytest.mark.parametrize("how", ["merge", "sync"])
def test_a_trial_merge_that_fails_is_no_answer(repo, how, monkeypatch):
    wt, at = _renamed_folder(repo, how)
    _git_answers(monkeypatch, 128, "no room")
    said = _merge(repo, wt).err if how == "merge" else sync(repo, item="T1", agent=ME).reason
    assert at.exists() and at.read_text() == MINE
    assert "could not tell" in said and "no room" in said


def test_a_rebase_is_followed_through_a_folder_renamed_and_renamed_back(repo, monkeypatch):
    """The base's old/x.txt goes to local/x.txt and back while the commits are replayed."""
    for n in range(4):
        _put(repo, f"old/f{n}.txt").write_text(f"file {n}\n" * 5)
    _git(repo, "add", "old")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    for old, new in (("old", "local"), ("local", "old")):
        _git(wt, "mv", old, new)
        _git(wt, "commit", "-qm", f"{old} is {new}")
    _land(repo, "old/x.txt")
    at = _put(wt, "local/x.txt")
    _git(repo, "config", "merge.directoryRenames", "true")
    out = _sync_by_rebase(repo, monkeypatch)
    assert at.exists() and at.read_text() == MINE
    assert out.data["status"] == "refused" and "local/x.txt" in out.reason


def test_a_rebase_takes_away_a_file_that_says_what_the_base_has(repo, monkeypatch):
    """The branch added it and took it back, the base has the same text: the last commit deletes it."""
    wt = _ignoring(repo)
    _base_adds(wt, "local.txt", MINE)
    _git(wt, "rm", "-q", "local.txt")
    _git(wt, "commit", "-qm", "taken back")
    at = _put(wt, "local.txt")
    _land(repo, "src/a.py")  # else the two commits are one and the same
    _base_adds(repo, "local.txt", MINE)
    out = _sync_by_rebase(repo, monkeypatch)
    assert at.exists() and at.read_text() == MINE
    assert out.data["status"] == "refused" and "local.txt" in out.reason


def test_a_rebase_past_an_odd_name_is_not_refused(repo, monkeypatch):
    wt = _ignoring(repo)
    _base_adds(wt, "\n", "x\n")
    _land(repo, "src/a.py")
    out = _sync_by_rebase(repo, monkeypatch)
    assert out.data["status"] == "rebased", out.reason


@pytest.mark.parametrize("ignored_too", [False, True])
def test_a_file_git_does_not_ignore_is_left_to_gits_own_refusal(repo, ignored_too):
    """git refuses over it and names it, and ddflow's hints read git's words."""
    wt = _ignoring(repo)
    for name in ("plain.txt", "local.txt"):
        _base_adds(wt, name, "the branch's\n")
    plain = _put(repo, "plain.txt")
    local = _put(repo, "local.txt") if ignored_too else None
    r = _merge(repo, wt)
    assert not r.ok and plain.read_text() == MINE
    if local:
        assert local.read_text() == MINE and "local.txt" in r.err and "plain.txt" not in r.err
    else:
        assert "would be overwritten by merge" in r.err and "plain.txt" in r.err


@pytest.mark.parametrize("kind", ["untouched", "other commits"])
def test_a_rebase_that_brings_the_very_text_of_an_ignored_file_goes_on(repo, kind, monkeypatch):
    wt = _ignoring(repo)
    _land(wt, "src/b.py")
    if kind == "other commits":
        _base_adds(wt, "local-other.txt", "for a moment\n")
        _git(wt, "rm", "-q", "local-other.txt")
        _git(wt, "commit", "-qm", "taken back")
    _base_adds(repo, "local.txt", MINE)
    at = _put(wt, "local.txt")
    out = _sync_by_rebase(repo, monkeypatch)
    assert out.data["status"] == "rebased", out.reason
    assert at.read_text() == MINE and "local.txt" in _git(wt, "ls-files")


def test_a_rebase_that_takes_such_a_file_along_with_its_folder_is_refused(repo, monkeypatch):
    """The base adds old/x.txt with the local file's text; the replayed rename moves it away."""
    for n in range(4):
        _put(repo, f"old/f{n}.txt").write_text(f"file {n}\n" * 5)
    _git(repo, "add", "old")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    _git(wt, "mv", "old", "new")
    (wt / ".gitignore").write_text("local*\nold\n")
    _git(wt, "commit", "-qam", "renamed")
    _base_adds(repo, "old/x.txt", MINE)
    at = _put(wt, "old/x.txt")
    _git(repo, "config", "merge.directoryRenames", "true")
    out = _sync_by_rebase(repo, monkeypatch)
    assert at.exists() and at.read_text() == MINE
    assert out.data["status"] == "refused" and "old/x.txt" in out.reason


@pytest.mark.parametrize("old_git", [True, False])
def test_a_file_is_followed_through_a_rename_of_each_side_in_turn(repo, old_git, monkeypatch):
    """The base calls old new, the branch calls new final: the branch's old/local.txt ends as final/local.txt."""
    for folder in ("old", "new"):
        for n in range(4):
            _put(repo, f"{folder}/f{n}.txt").write_text(f"{folder} {n}\n" * 5)
    _git(repo, "add", "old", "new")
    _git(repo, "commit", "-qm", "folders")
    wt = _ignoring(repo)
    _base_adds(wt, "old/local.txt")
    _git(wt, "mv", "new", "final")
    _git(wt, "commit", "-qam", "new is final")
    for n in range(4):
        _git(repo, "mv", f"old/f{n}.txt", f"new/g{n}.txt")
    _git(repo, "commit", "-qm", "old is new")
    at = _put(wt, "final/local.txt")
    _git(repo, "config", "merge.directoryRenames", "true")
    if old_git:
        _git_answers(monkeypatch, 129, "usage: git merge-tree")
    out = _sync_by_rebase(repo, monkeypatch)
    assert at.exists() and at.read_text() == MINE
    assert out.data["status"] == "refused" and "final/local.txt" in out.reason


def test_a_rebase_that_moves_another_file_onto_such_a_one_is_refused(repo, monkeypatch):
    """The base has old/local.txt and new/local.txt; the replayed rename of old to new brings them together."""
    for n in range(4):
        _put(repo, f"old/f{n}.txt").write_text(f"file {n}\n" * 5)
    _git(repo, "add", "old")
    _git(repo, "commit", "-qm", "a folder")
    wt = _ignoring(repo)
    _git(wt, "mv", "old", "new")
    _git(wt, "commit", "-qm", "renamed")
    _base_adds(repo, "old/local.txt", "another text\n")
    _base_adds(repo, "new/local.txt", MINE)
    at = _put(wt, "new/local.txt")
    _git(repo, "config", "merge.directoryRenames", "true")
    out = _sync_by_rebase(repo, monkeypatch)
    assert at.exists() and at.read_text() == MINE
    assert out.data["status"] == "refused" and "new/local.txt" in out.reason
