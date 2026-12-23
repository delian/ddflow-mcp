"""What a git command in a test's source lists or searches, read from its ast (`testscope_reads`).

``run(["git", "-C", ROOT, "ls-files"])`` or ``git(ROOT, "grep", "x", "--", "pkg")`` reads a tree
without a glob. Nothing here runs git."""

from __future__ import annotations

import ast
from pathlib import PurePosixPath

#: The git commands that list or search a whole tree, as a test spells them in an argument list.
_GIT_LISTS = frozenset({"ls-files", "grep"})


def listing(node: ast.Call) -> tuple[ast.expr | None, list[str]]:
    """``(where, globs)`` of a git call that lists a tree: the pathspecs after ``--``, else all of
    it. ``where`` is None when ``node`` is no such call or does not say where it runs."""
    argv = node.args[0].elts if node.args and isinstance(node.args[0], ast.List) else node.args
    words = [a.value if isinstance(a, ast.Constant) else None for a in argv]
    if not _GIT_LISTS.intersection(w for w in words if isinstance(w, str)):
        return None, []
    after = words[words.index("--") + 1 :] if "--" in words else []
    specs = [w for w in after if isinstance(w, str)]
    return _git_directory(node, argv, words), [_pathspec(w) for w in specs] or ["**/*"]


def _pathspec(spec: str) -> str:
    """A git pathspec as a glob of ours: git's ``*`` crosses directories (``*.py`` is every Python
    file at any depth), a plain name is a file or a whole directory, magic (``:(glob)``) is all."""
    if spec.startswith(":"):
        return "**/*"
    if any(c in spec for c in "*?["):
        head, _, tail = spec.rpartition("/")
        return f"{head}/**/{tail}" if head else f"**/{tail}"
    return spec if PurePosixPath(spec).suffix else f"{spec}/**/*"


def _git_directory(node: ast.Call, argv: list[ast.expr], words: list) -> ast.expr | None:
    """Where the git command ``argv`` runs: its ``-C``, the call's ``cwd=``, or the first argument
    of a helper (``git(ROOT, "ls-files")``). None when the call does not say."""
    if "-C" in words[:-1]:
        return argv[words.index("-C") + 1]
    if words[0] == "git":
        return next((k.value for k in node.keywords if k.arg == "cwd"), None)
    return argv[0] if words[0] is None else None
