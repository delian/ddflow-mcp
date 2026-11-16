"""The branch fixtures build the repositories the branch tests need, and no branch test
duplicates them.

These tests assert the *fixture's* structure -- which branches exist, where the primary
HEAD is, whether origin/HEAD is set -- not what ``default_branch`` resolves to: that is the
subject of the resolver's own regression tests, which import these fixtures.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import branch_fixtures as BF


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def _branch_exists(root: Path, branch: str) -> bool:
    return _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _current(root: Path) -> str:
    return _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


@pytest.mark.parametrize("default", ["develop", "master", "trunk"])
def test_branch_repo_has_the_declared_default_and_primary_on_feature(tmp_path, default):
    repo = BF.make_branch_repo(tmp_path / "r", default=default)

    assert repo.default == default
    assert _branch_exists(repo.root, default), "the declared default branch does not exist"
    # The primary is on the feature branch, NOT the default branch, so the resolver's
    # "current HEAD" fallback cannot quietly stand in for it either.
    assert _current(repo.root) == repo.feature
    # The bare origin published the default branch at init.
    assert (
        _git(repo.remote, "show-ref", "--verify", "--quiet", f"refs/heads/{default}").returncode
        == 0
    )


@pytest.mark.parametrize("default", ["develop", "master", "trunk"])
def test_branch_repo_has_no_origin_head(tmp_path, default):
    repo = BF.make_branch_repo(tmp_path / "r", default=default)

    # origin/HEAD is what a clone would set; these fixtures must NOT have it, so the
    # resolver's first source is deliberately absent.
    r = _git(repo.root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    assert r.returncode != 0, "the fixture unexpectedly set origin/HEAD"


def test_gitflow_repo_builds_the_trio(tmp_path):
    g = BF.make_gitflow_repo(tmp_path / "gf")

    for branch in (g.main, g.develop, g.feature, g.release, g.hotfix):
        assert _branch_exists(g.root, branch), f"{branch} is not a branch"
    # develop carries integration work main has not seen; the feature builds on develop.
    assert _is_ancestor(g.root, g.main, g.develop)
    assert not _is_ancestor(g.root, g.develop, g.main), "develop should be ahead of main"
    assert _is_ancestor(g.root, g.develop, g.feature)
    assert _current(g.root) == g.develop
