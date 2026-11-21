"""Shared repositories for branch tests: the default branch is never assumed to be ``main``.

``ddflow.infra.worktree.default_branch`` and every branch-relative computation must treat
the branch names as data, not constants (D-item-base-branch). The tests that prove it need
repositories whose default branch is *not* ``main`` -- develop, master, trunk -- each built
with the two properties that defeat the naive resolver:

* no ``origin/HEAD`` -- a clone normally sets it, and it is the resolver's first source;
* the primary checkout sits on a *feature* branch -- so "the current HEAD" is also wrong.

``make_branch_repo`` builds such a repository and records the *intended* default branch as
ground truth, so a branch test can assert against what the repo actually is rather than
re-derive it. ``make_gitflow_repo`` builds the gitflow trio (production + develop + a
feature branch, with a release and a hotfix for shape) used by the gitflow-specific tests.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

#: The feature branch each branch fixture leaves checked out in the primary, so its current
#: HEAD is deliberately NOT the default branch.
DEFAULT_FEATURE = "feature/work"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=check
    )


def _user(repo: Path) -> None:
    for key, value in (
        ("user.email", "t@example.com"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
    ):
        _git(repo, "config", key, value)


def _commit(repo: Path, name: str, message: str) -> None:
    (repo / name).write_text(f"{message}\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", message)


@dataclass(frozen=True)
class BranchRepo:
    """A repository whose default branch is ``default``, not (necessarily) ``main``.

    ``remote`` is the bare origin; ``refs/remotes/origin/HEAD`` is deliberately *not* set,
    and the primary checkout is on ``feature`` so neither of the resolver's usual
    fallbacks (origin/HEAD, then the current HEAD) names the default branch.
    """

    root: Path
    remote: Path
    default: str
    feature: str


def make_branch_repo(
    root: Path, *, default: str, feature: str = DEFAULT_FEATURE, remote: Path | None = None
) -> BranchRepo:
    """A repository initialized with ``-b default``, published to a bare origin, and left
    on ``feature`` -- with no ``origin/HEAD``, so only the recorded ``default`` names it.

    ``root`` is the working checkout to create (a fresh subdir of the caller's ``tmp_path``).
    ``remote`` is where the bare origin goes; when None, ``<root>.git`` beside ``root``.
    """
    subprocess.run(["git", "init", "-q", "-b", default, str(root)], check=True)
    _user(root)
    _commit(root, "README.md", "init")
    origin = remote if remote is not None else root.parent / f"{root.name}.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(root, "remote", "add", "origin", str(origin))
    # Pushing publishes the branch but, unlike a clone, never creates refs/remotes/origin/HEAD.
    _git(root, "push", "-q", "origin", default)
    _git(root, "checkout", "-qb", feature)
    _commit(root, "feature.txt", "feature work")
    return BranchRepo(root=root, remote=origin, default=default, feature=feature)


@dataclass(frozen=True)
class GitflowRepo:
    """A gitflow repository: production + develop with a feature, release and hotfix branch.

    ``main`` is the released branch; ``develop`` is ahead of it with integration work. The
    primary checkout is left on ``develop``.
    """

    root: Path
    main: str
    develop: str
    feature: str
    release: str
    hotfix: str


def make_gitflow_repo(
    root: Path,
    *,
    main: str = "main",
    develop: str = "develop",
    feature: str = "feature/trio",
    release: str = "release/v1.0.0",
    hotfix: str = "hotfix/v1.0.1",
) -> GitflowRepo:
    """The nvie trio plus one branch of each supporting kind, keepable as one fixture.

    Topology: ``main`` holds the initial commit; ``develop`` forks from it and adds
    integration work; ``feature`` forks from develop; ``release`` forks from develop;
    ``hotfix`` forks from ``main``. The primary ends on ``develop``.
    """
    subprocess.run(["git", "init", "-q", "-b", main, str(root)], check=True)
    _user(root)
    _commit(root, "README.md", "initial release")
    _git(root, "checkout", "-qb", develop)
    _commit(root, "develop.txt", "integrate")
    _git(root, "checkout", "-qb", feature, develop)
    _commit(root, "feature.txt", "feature")
    _git(root, "checkout", "-qb", release, develop)
    _commit(root, "release.txt", "release candidate")
    _git(root, "checkout", "-qb", hotfix, main)
    _commit(root, "hotfix.txt", "hotfix")
    _git(root, "checkout", "-q", develop)
    return GitflowRepo(
        root=root, main=main, develop=develop, feature=feature, release=release, hotfix=hotfix
    )
