"""B-sync-overwrites-ignored-files: git merges over a file it ignores and says nothing, so a sync could
replace the only copy of a local file with one the base adds at its path."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_sync_command import ME, _claimed, _git, _land

from ddflow.api.lifecycle.sync import sync

MINE = "mine, and nowhere else\n"


def _ignoring(repo) -> Path:
    """A claimed worktree that ignores ``local*``, behind a base that is about to add one."""
    (repo / ".gitignore").write_text("local*\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore local files")
    return _claimed(repo)


def _base_adds(repo, path: str, text: str = "the base's\n") -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "-f", path)
    _git(repo, "commit", "-qm", f"add {path}")


def _put(wt: Path, where: str) -> Path:
    at = wt / where
    at.parent.mkdir(parents=True, exist_ok=True)
    at.write_text(MINE)
    return at


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
@pytest.mark.parametrize(
    ("mine", "added"),
    [
        ("local.txt", "local.txt"),
        ("local/deep/a.txt", "local"),
        ("local", "local/a.txt"),
        ("local/sub", "local/sub/a.txt"),
    ],
    ids=["at the path", "below it", "above it", "above it, deeper"],
)
def test_an_ignored_file_in_the_way_is_not_overwritten(repo, mine, added, strategy, monkeypatch):
    wt = _ignoring(repo)
    at, before = _put(wt, mine), _git(wt, "rev-parse", "HEAD")
    _base_adds(repo, added)
    if strategy == "rebase":
        from ddflow.services import branchsync as BS

        real = BS.sync
        monkeypatch.setattr(BS, "sync", lambda *a, **kw: real(*a, **{**kw, "strategy": "rebase"}))
    out = sync(repo, item="T1", agent=ME)
    assert at.read_text() == MINE
    assert out.exit == 3 and out.data["status"] == "refused"
    assert out.reason.count(mine) >= 1 and "\n  " not in out.reason
    assert mine in out.reason and "--keep-local" in out.reason
    assert _git(wt, "rev-parse", "HEAD") == before


def test_an_ignored_link_in_the_way_stays(repo, tmp_path):
    wt = _ignoring(repo)
    (tmp_path / "elsewhere").write_text(MINE)
    (wt / "local.txt").symlink_to(tmp_path / "elsewhere")
    _base_adds(repo, "local.txt")
    out = sync(repo, item="T1", agent=ME)
    assert (wt / "local.txt").is_symlink() and out.data["status"] == "refused"
    assert (tmp_path / "elsewhere").read_text() == MINE


def test_keep_local_brings_the_base_in_and_keeps_the_file(repo):
    wt = _ignoring(repo)
    _put(wt, "local.txt")
    _base_adds(repo, "local.txt")
    out = sync(repo, item="T1", agent=ME, keep_local=True)
    assert out.data["status"] == "merged" and (wt / "local.txt").read_text() == "the base's\n"
    assert (Path(out.data["kept_copy"]) / "files/local.txt").read_text() == MINE


def test_ignored_files_that_lose_nothing_do_not_stop_a_sync(repo):
    """One elsewhere, and one that already says what the base adds."""
    wt = _ignoring(repo)
    _put(wt, "local-other.txt")
    (wt / "local.txt").write_text("the base's\n")
    _base_adds(repo, "local.txt")
    _land(repo, "src/a.py")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "merged", out.reason
    assert (wt / "local-other.txt").read_text() == MINE


def test_the_bases_text_with_other_line_ends_is_the_same_text(repo):
    wt = _ignoring(repo)
    _git(repo, "config", "core.autocrlf", "true")
    _git(repo, "config", "core.safecrlf", "false")
    (wt / "local.txt").write_bytes(b"the base's\r\n")
    _base_adds(repo, "local.txt")
    assert sync(repo, item="T1", agent=ME).data["status"] == "merged"
