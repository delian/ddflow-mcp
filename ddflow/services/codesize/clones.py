"""Near-clone functions, found mechanically from normalised tokens.

A function's tokens are taken without comments, docstrings or layout; every name that is not
a keyword or an attribute becomes ``N``, every string (an f-string with its
expressions, on every Python) ``S`` and every number ``0``. Equal
sequences are RENAMED clones; sequences whose k-token windows overlap by ``similarity``
(Jaccard) are NEAR clones. A group is a candidate to read, never a proof that one member
can replace another.
"""

from __future__ import annotations

import ast
import io
import keyword
import tokenize
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

_SKIPPED = (
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENDMARKER,
)
#: Python 3.12+ splits an f-string into tokens; before, it is one STRING.
_FSTART = getattr(tokenize, "FSTRING_START", None)
_FEND = getattr(tokenize, "FSTRING_END", None)


@dataclass(frozen=True)
class Function:
    path: str
    line: int
    name: str
    size: int  # bytes of its source lines
    tokens: tuple[str, ...]
    end: int = 0

    def holds(self, other: Function) -> bool:
        """Is ``other`` written inside this function? A closure is no clone of its owner."""
        return self.path == other.path and self.line <= other.line and other.end <= self.end


@dataclass(frozen=True)
class Group:
    kind: str  # "renamed" | "near"
    members: tuple[Function, ...]

    @property
    def extra(self) -> int:
        """Bytes beyond the biggest member: the most a merge of the group could remove."""
        return sum(f.size for f in self.members) - max(f.size for f in self.members)


def _normal(source: str) -> tuple[str, ...]:
    out: list[str] = []
    previous = ""
    inside = 0  # depth of f-strings: the whole literal is one S on every Python
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == _FSTART:
            out.extend(["S"] if not inside else [])
            inside += 1
        elif tok.type == _FEND:
            inside -= 1
        if inside or tok.type in (_FSTART, _FEND, *_SKIPPED):
            continue
        if tok.type == tokenize.NAME and not keyword.iskeyword(tok.string):
            out.append(tok.string if previous == "." else "N")
        elif tok.type == tokenize.STRING:
            out.append("S")
        elif tok.type == tokenize.NUMBER:
            out.append("0")
        else:
            out.append(tok.string)
        previous = tok.string
    return tuple(out)


def _body_source(lines: list[str], node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The function from its ``def`` to its end, docstring dropped, dedented."""
    body = node.body
    first = body[0]
    skip: set[int] = set()
    if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant):
        skip = set(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    indent = node.col_offset
    end = node.end_lineno or node.lineno
    return "".join(
        lines[n - 1][indent:] if lines[n - 1].strip() else "\n"
        for n in range(node.lineno, end + 1)
        if n not in skip
    )


def functions(sources: dict[str, str], min_tokens: int) -> list[Function]:
    """Every function and method of at least ``min_tokens`` normalised tokens."""
    out: list[Function] = []
    for path, text in sorted(sources.items()):
        lines = text.splitlines(keepends=True)
        for node in ast.walk(ast.parse(text, path)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            try:
                tokens = _normal(_body_source(lines, node))
            except (tokenize.TokenError, IndentationError):
                # A continuation line left of the def cannot be dedented; the AST dump
                # still gives a stable, if coarser, sequence.
                tokens = tuple(ast.dump(node, annotate_fields=False).replace("(", " ( ").split())
            if len(tokens) >= min_tokens:
                size = sum(len(line.encode()) for line in lines[node.lineno - 1 : node.end_lineno])
                out.append(
                    Function(path, node.lineno, node.name, size, tokens, node.end_lineno or 0)
                )
    return out


def _windows(tokens: tuple[str, ...], k: int) -> frozenset[int]:
    return frozenset(hash(tokens[i : i + k]) for i in range(max(len(tokens) - k + 1, 1)))


def _near_pairs(
    reps: list[Function], similarity: float, k: int, common: int
) -> Iterable[tuple[int, int]]:
    """Index pairs of ``reps`` whose windows overlap enough. Candidates come from windows
    that at most ``common`` functions hold, so boilerplate does not pair everything."""
    windows = [_windows(f.tokens, k) for f in reps]
    holders: dict[int, list[int]] = defaultdict(list)
    for i, found in enumerate(windows):
        for w in found:
            holders[w].append(i)
    for i, mine in enumerate(windows):
        candidates = {j for w in mine if len(holders[w]) <= common for j in holders[w] if j > i}
        for j in candidates:
            if reps[i].holds(reps[j]) or reps[j].holds(reps[i]):
                continue
            other = windows[j]
            if min(len(mine), len(other)) < similarity * max(len(mine), len(other)):
                continue
            shared = len(mine & other)
            if shared >= similarity * (len(mine) + len(other) - shared):
                yield i, j


def _root(parent: list[int], i: int) -> int:
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def groups(
    sources: dict[str, str],
    min_tokens: int = 50,
    similarity: float = 0.8,
    window: int = 5,
    common: int = 40,
) -> list[Group]:
    """The clone groups, the ones that could remove most first. A near group is a chain of
    similar pairs, so its two ends may differ more than ``similarity`` says."""
    same: dict[tuple[str, ...], list[Function]] = defaultdict(list)
    for f in functions(sources, min_tokens):
        same[f.tokens].append(f)
    reps = [members[0] for members in same.values()]
    parent = list(range(len(reps)))
    for i, j in _near_pairs(reps, similarity, window, common):
        parent[_root(parent, i)] = _root(parent, j)
    joined: dict[int, list[int]] = defaultdict(list)
    for i in range(len(reps)):
        joined[_root(parent, i)].append(i)
    out: list[Group] = []
    for indexes in joined.values():
        members = tuple(f for i in indexes for f in same[reps[i].tokens])
        if len(members) > 1:
            out.append(Group("renamed" if len(indexes) == 1 else "near", members))
    return sorted(out, key=lambda g: (-g.extra, g.members[0].path, g.members[0].line))
