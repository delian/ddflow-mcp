"""Whether a Python change can alter behaviour: the parse trees, shebang, file mode and tool
directives of a file at two refs, read from git. `docsonly` decides what a "yes" excuses."""

from __future__ import annotations

import ast
import io
import tokenize

from ..infra import worktree as W
from . import commentsyntax as CS


def _ast_unchanged(
    tree,
    base: str,
    paths: list[str],
    *,
    docstrings: bool = False,
    directive=CS.DIRECTIVE,
    head: str = "HEAD",
) -> bool:
    """True when every changed path is a Python file whose AST is the same at ``base`` and at
    ``head`` -- so the change is format-only or comment-only (a `#` comment is not in the AST, and
    ``ast`` does not record whitespace or indentation). The AST is the one thing a formatter and
    a comment edit keep identical while a logic change -- indentation into a block, a starred
    unpacking, a value edit -- mutates, so it is the SOUND test that `git diff -w` was not
    (`-w` calls Python indentation "unchanged", grok rubber-duck finding). A file that cannot be
    read at either ref, is not ``.py``, or does not parse is NOT a format-only claim: fail closed.
    """
    for p in paths:
        if not p.endswith(".py"):
            return False
        if not _is_regular(tree, base, p) or not _is_regular(tree, head, p):
            return False
        if _mode(tree, base, p) != _mode(tree, head, p):
            return False
        before = _show(tree, base, p)
        after = _show(tree, head, p)
        if (
            before is None
            or after is None
            or not _py_ast_equal(before, after, docstrings, directive)
        ):
            return False
    return True


def _without_docstrings(mod: ast.AST) -> ast.AST:
    """``mod`` with every module, class and function docstring removed (an emptied body keeps a
    ``pass``): two sources then match when they differ only in those documents."""
    for node in ast.walk(mod):
        body = getattr(node, "body", None)
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if body and isinstance(body[0], ast.Expr):
            val = body[0].value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                node.body = body[1:] or ([] if isinstance(node, ast.Module) else [ast.Pass()])
    return mod


def _py_ast_equal(
    before: bytes, after: bytes, docstrings: bool = False, directive=CS.DIRECTIVE
) -> bool:
    """Do two Python sources describe the same module AND the same shebang? ``ast.parse`` is
    given the RAW byte content, so PEP 263 encoding-cookie detection applies and distinct
    non-UTF-8 bytes never collapse (the string values a latin-1 file holds are read as the
    bytes they are, not as U+FFFD). Comments and whitespace are still absent from the AST, so
    AST equality is exactly "no behavior change" for a formatter or a `#` comment edit; a
    docstring IS in the AST, so it is equal only when ``docstrings`` strips them first (a
    docstring edit is "docstring", not "comment": a test can read it, as help text). The shebang (line 0 at column 0,
    the interpreter that runs the file on exec) is the one semantic comment the AST ignores,
    so it is part of the signature and changed by a leading space."""
    try:
        one, two = ast.parse(before), ast.parse(after)
        if docstrings:
            one, two = _without_docstrings(one), _without_docstrings(two)
        if ast.dump(one) != ast.dump(two):
            return False
    except (SyntaxError, ValueError, TypeError, MemoryError):
        return False
    if _shebang(before) != _shebang(after):
        return False
    if directive is None:  # the default tier: comments are not read
        return True
    seen = _directives(before, directive, docstrings)
    return seen is not None and seen == _directives(after, directive, docstrings)


def _directives(
    src: bytes, directive=CS.DIRECTIVE, docstrings: bool = False
) -> list[tuple[str, tuple[int, int], bool]] | None:
    """The comments of ``src`` that a tool reads, each with the ordinal of the statement it
    attaches to (the one it trails, else the next one) and whether it trails code. Two sources
    with equal parse trees agree on the ordinal exactly when a suppression still guards the same
    statement, whatever the formatting. ``docstrings`` numbers the statements without the
    docstrings, as the compared trees do. None when ``src`` cannot be parsed or tokenized."""
    try:
        tree = ast.parse(src)
        if docstrings:
            tree = _without_docstrings(tree)
        stmts = sorted(  # the `pass` standing in for a lone docstring has no line
            (n for n in ast.walk(tree) if isinstance(n, ast.stmt) and hasattr(n, "lineno")),
            key=lambda n: (_start(n), n.col_offset),
        )
        found: list[tuple[str, tuple[int, int], bool]] = []
        for t in tokenize.tokenize(io.BytesIO(src).readline):
            if t.type != tokenize.COMMENT or not directive.search(t.string):
                continue
            line = t.start[0]
            trailing = bool(t.line[: t.start[1]].strip())
            found.append((t.string, _attached(stmts, line, trailing), trailing))
        return found
    except (tokenize.TokenError, SyntaxError, IndentationError, ValueError, MemoryError):
        return None


def _start(n) -> int:
    """First line of statement ``n``: a decorated definition starts at its first decorator, not
    at its `def` (``lineno``), so a suppression moved between decorator lines tells apart."""
    return min([n.lineno, *(d.lineno for d in getattr(n, "decorator_list", ()))])


def _attached(stmts: list, line: int, trailing: bool) -> tuple[int, int]:
    """(ordinal in ``stmts``, line offset into it) of the statement a comment on ``line``
    attaches to: the innermost one spanning the line when it trails code, else the first one
    after it; (-1, 0) when there is none. The offset tells lines of one statement apart."""
    at = -1
    for i, n in enumerate(stmts):
        end = getattr(n, "end_lineno", n.lineno)
        if trailing and _start(n) <= line <= end:
            at = i  # the last one starting before the line that spans it is the innermost
        elif not trailing and _start(n) > line:
            return i, _start(n) - line
    return (at, line - _start(stmts[at])) if at >= 0 else (-1, 0)


def _shebang(src: bytes) -> bytes:
    """Line 0 when it is a shebang (`#!` at column 0), else b'' -- the file's exec behavior.
    The raw bytes up to the first newline, `\\r` included, so a CRLF ending (a `\\r` Python
    folds into the interpreter path on exec) is a different shebang from the LF one."""
    first = src.split(b"\n", 1)[0] if b"\n" in src else src
    return first if first.startswith(b"#!") else b""


def _show(tree, ref: str, path: str) -> bytes | None:
    """The raw bytes of ``path`` at ``ref`` in ``tree``, or None when git cannot read it. The
    raw bytes are handed to ``ast.parse`` themselves, so the encoding cookie of the file is
    the one that decides how they decode."""
    r = W.git(tree, "show", f"{ref}:{path}", binary=True)
    if not r.ok or r.out_bytes is None:
        return None
    return r.out_bytes


def _mode(tree, ref: str, path: str) -> str | None:
    """The file mode at ``ref`` (the leading ``100644``/``100755`` of ``git ls-tree``), or None
    when git cannot read it. A mode-only change (``chmod +x``) changes executability, which the
    blob-comparing ``_show`` cannot see, so it is compared here: a mode that moved is a
    behavior change, never a format-only claim."""
    # `:(literal)` pathspec magic: `git ls-tree` treats its path arguments as glob
    # PATTERNS, so a tracked file whose name contains a glob metacharacter (``a*.py``)
    # would match several entries and read back the first match's mode. Literal match a
    # path so a metachar in the name stays part of the name, never a pattern.
    r = W.git(tree, "ls-tree", ref, "--", f":(literal){path}")
    if not r.ok or not r.out:
        return None
    return r.out.split(" ", 1)[0]


def _is_regular(tree, ref: str, path: str) -> bool:
    """Whether ``path`` at ``ref`` is a regular file (``100644``/``100755``), not a symbolic
    link (``120000``) or a gitlink (``160000``): ``_show`` returns a symlink's TARGET text, so
    a retarget that keeps the parsed text identical would otherwise read as "unchanged"."""
    return _mode(tree, ref, path) in ("100644", "100755")
