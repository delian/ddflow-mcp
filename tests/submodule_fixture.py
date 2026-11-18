"""A real git repository holding a real submodule, for the submodule-safety tests.

Real, not mocked: every claim in them is about what git does with an uninitialised submodule
in a fresh worktree (an empty directory the parent repository silently answers for)."""

from __future__ import annotations

import subprocess
from pathlib import Path

#: The submodule's path in the parent, and a file beside it that is the parent's own.
SUB = "vendor/lib"


def git(where: Path, *args: str) -> str:
    """`git -C where *args`, file-transport submodules allowed (a local clone is the fixture)."""
    done = subprocess.run(
        ["git", "-C", str(where), "-c", "protocol.file.allow=always", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _identity(where: Path) -> None:
    for k, v in (
        ("user.email", "t@example.com"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
    ):
        git(where, "config", k, v)


def with_submodule(repo: Path) -> Path:
    """Add a submodule at `vendor/lib` to the conftest `repo`, committed; the repo."""
    origin = repo.parent / "lib-origin"
    origin.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    _identity(origin)
    (origin / "lib.c").write_text("int lib(void) { return 1; }\n")
    git(origin, "add", "lib.c")
    git(origin, "commit", "-qm", "lib")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('app')\n")
    git(repo, "add", "src/app.py")
    git(repo, "submodule", "add", "-q", str(origin), SUB)
    git(repo, "commit", "-qm", "add the submodule")
    return repo


def fresh_tree(repo: Path, name: str = "tree") -> Path:
    """A new linked worktree of `repo`: git leaves its submodules as empty directories."""
    tree = repo.parent / name
    git(repo, "worktree", "add", "-q", str(tree), "-b", name)
    return tree
