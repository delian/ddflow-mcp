"""What a git command in a test's source lists or searches, read from its ast (`testscope_reads`).

``run(["git", "-C", ROOT, "ls-files"])`` or ``git(ROOT, "grep", "x", "--", "pkg")`` reads a tree
without a glob. Nothing here runs git."""

from __future__ import annotations

import ast

#: The git commands that list or search a whole tree, as a test spells them in an argument list.
_GIT_LISTS = frozenset({"ls-files", "grep"})


def listing(node: ast.Call, called: str) -> tuple[ast.expr | None, list[str]]:
    """``(where, globs)`` of a git call that lists a tree: the pathspecs after ``--``, else all of
    it. ``where`` is None when ``node`` is no such call or does not say where it runs. The program
    of an argument list, or the dotted name ``called`` of a helper, must say git."""
    argv = node.args[0].elts if node.args and isinstance(node.args[0], ast.List) else node.args
    words = [a.value if isinstance(a, ast.Constant) else None for a in argv]
    if not _GIT_LISTS.intersection(w for w in words if isinstance(w, str)):
        return None, []
    program = called if argv is node.args else words[0] or ast.unparse(argv[0])
    if "git" not in program.lower():
        return None, []
    after = words[words.index("--") + 1 :] if "--" in words else []
    specs = [w for w in after if isinstance(w, str)]
    return _git_directory(node, argv, words), [g for w in specs for g in _pathspec(w)] or ["**/*"]


def _pathspec(spec: str) -> list[str]:
    """A git pathspec as globs of ours: git's ``*`` crosses directories (``*.py`` is every Python
    file at any depth), a plain name is that file or all below that directory, magic (``:(glob)``)
    is taken as everything."""
    if spec.startswith(":"):
        return ["**/*"]
    if any(c in spec for c in "*?["):
        head, _, tail = spec.rpartition("/")
        return [f"{head}/**/{tail}" if head else f"**/{tail}"]
    return [spec, f"{spec}/**/*"]


def _git_directory(node: ast.Call, argv: list[ast.expr], words: list) -> ast.expr | None:
    """Where the git command ``argv`` runs: its global ``-C`` (before the subcommand: `grep -C` is
    lines of context), the call's ``cwd=``, or the first argument of a helper
    (``git(ROOT, "ls-files")``). None when the call does not say."""
    before = words[: next(i for i, w in enumerate(words) if w in _GIT_LISTS)]
    if "-C" in before[:-1]:
        return argv[before.index("-C") + 1]
    if words[0] == "git" or argv is not node.args:  # an argument list, whatever names the program
        return next((k.value for k in node.keywords if k.arg == "cwd"), None)
    return argv[0] if before else None  # `git("ls-files")` does not say
