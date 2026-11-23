"""release_commit (scripts/ci/compat-matrix) on a throwaway history (bug Bb2bfc7984b).

The real history holds two `release 0.1.3` commits (and two `release 0.1.2`): the release
workflow ran twice on one tree. They carry the same tree, so the choice between them cannot
change what is built; it must be deterministic and visible, not a refusal. A refusal stays
for the genuinely ambiguous: candidates whose trees differ.

Fast: no wheel is built, so this file is not marked slow.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_loader = importlib.machinery.SourceFileLoader(
    "compat_matrix", str(ROOT / "scripts/ci/compat-matrix")
)
_spec = importlib.util.spec_from_loader("compat_matrix", _loader)
assert _spec
MATRIX = importlib.util.module_from_spec(_spec)
_loader.exec_module(MATRIX)

DATE = "2026-09-30T16:19:20+00:00"


def git(repo: Path, *args: str, date: str = DATE) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    for key in ("PYTHONPATH", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.email=t@e.com",
            "-c",
            "user.name=T",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def commit(repo: Path, subject: str, version: str, *, extra: str = "", date: str = DATE) -> str:
    (repo / "ddflow").mkdir(exist_ok=True)
    (repo / "ddflow" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (repo / "extra.txt").write_text(extra)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", subject, date=date)
    return git(repo, "rev-parse", "HEAD")


def merge(repo: Path, branch: str) -> None:
    git(repo, "merge", "-q", "--no-ff", "-X", "ours", "-m", f"merge {branch}", branch)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def two_release_commits(repo: Path) -> tuple[str, str]:
    """The real shape: two commits, one subject, one tree, forked from different parents."""
    base = commit(repo, "base", "0.1.2")
    first = commit(repo, "release 0.1.3", "0.1.3")
    git(repo, "checkout", "-q", "-b", "other", base)
    git(repo, "commit", "-q", "--allow-empty", "-m", "a different parent")
    second = commit(repo, "release 0.1.3", "0.1.3")
    git(repo, "checkout", "-q", "main")
    merge(repo, "other")  # both end up in main's history, as the real pair did
    return first, second


def test_two_release_commits_with_one_tree_pick_the_same_one_every_time(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = two_release_commits(repo)
    chosen = MATRIX.release_commit("0.1.3", root=repo)
    assert chosen == min(first, second)  # same date, same tree: the lowest id, always
    assert all(MATRIX.release_commit("0.1.3", root=repo) == chosen for _ in range(3))
    err = capsys.readouterr().err
    assert chosen in err and "0.1.3" in err  # visible: it says which it chose and from what
    assert first in err and second in err


def test_the_oldest_release_commit_wins_over_a_younger_one(repo: Path) -> None:
    commit(repo, "release 0.1.3", "0.1.3", date="2026-09-30T10:00:00+00:00")
    older = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "--orphan", "late")
    commit(repo, "release 0.1.3", "0.1.3", date="2026-09-30T18:00:00+00:00")
    git(repo, "checkout", "-q", "main")
    assert MATRIX.release_commit("0.1.3", root=repo) == older


def test_release_commits_with_different_trees_are_still_ambiguous(repo: Path) -> None:
    base = commit(repo, "base", "0.1.2")
    commit(repo, "release 0.1.3", "0.1.3", extra="one")
    git(repo, "checkout", "-q", "-b", "other", base)
    commit(repo, "release 0.1.3", "0.1.3", extra="two")
    git(repo, "checkout", "-q", "main")
    merge(repo, "other")
    with pytest.raises(SystemExit, match="more than one commit"):
        MATRIX.release_commit("0.1.3", root=repo)


def test_a_commit_named_release_that_declares_another_version_is_not_a_candidate(
    repo: Path,
) -> None:
    commit(repo, "release 0.1.3", "0.1.4")  # mislabelled
    good = commit(repo, "release 0.1.3", "0.1.3")
    assert MATRIX.release_commit("0.1.3", root=repo) == good


def test_a_tag_wins_and_an_unreleased_version_is_none(repo: Path) -> None:
    one = commit(repo, "release 0.1.3", "0.1.3")
    commit(repo, "release 0.1.3", "0.1.3", extra="x")
    git(repo, "tag", "v0.1.3", one)
    assert MATRIX.release_commit("0.1.3", root=repo) == one
    assert MATRIX.release_commit("9.9.9", root=repo) is None


def test_a_release_commit_off_the_checked_out_history_never_beats_the_mainline_one(
    repo: Path,
) -> None:
    base = commit(repo, "base", "0.1.2")
    git(repo, "checkout", "-q", "-b", "stale", base)
    commit(repo, "release 0.1.3", "0.1.3", date="2026-09-30T08:00:00+00:00")  # older
    git(repo, "checkout", "-q", "main")
    mainline = commit(repo, "release 0.1.3", "0.1.3", date="2026-09-30T20:00:00+00:00")
    assert MATRIX.release_commit("0.1.3", root=repo) == mainline


def test_a_release_commit_only_on_another_ref_is_still_found(repo: Path) -> None:
    base = commit(repo, "base", "0.1.2")
    git(repo, "checkout", "-q", "-b", "elsewhere", base)
    other = commit(repo, "release 0.1.3", "0.1.3")
    git(repo, "checkout", "-q", "main")
    assert MATRIX.release_commit("0.1.3", root=repo) == other
