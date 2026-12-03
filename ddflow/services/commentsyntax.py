"""Which edits to a source file cannot change what it does, for any language (the trivial tier).

The trivial tier (`docsonly`) skips ci, review and unneeded test runs for a change that alters no
behaviour. What a comment is differs per language, so the answer comes from a per-language
descriptor (`Syntax`), never from Python syntax hard-coded in the caller. Python keeps its exact
test (the AST); every other described language gets a conservative text rule, and a language with
no descriptor is CODE: an unknown file is never trivial.

The text rule, for a language without an exact test: only WHOLE-LINE comments and blank lines may
differ. Everything else, trailing comments and formatting included, must be byte-identical, so a
line the rule cannot read can only make the change non-trivial, never trivial. A file that may hold
a multi-line string (where a comment-looking line is data) is never judged, and neither is an edit
to a comment a tool reads (a lint or type suppression, a build constraint, a compiler directive).
The descriptors are data: a project's own languages belong in the config route filed as
DX-trivial-tier-knob.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Syntax:
    """The comment syntax of one language family."""

    name: str
    suffixes: tuple[str, ...]
    line: tuple[str, ...] = ()  #: whole-line comment openers
    block: tuple[tuple[str, str], ...] = ()  #: block comment (open, close) pairs
    doc: tuple[str, ...] = ()  #: openers of a doc comment (data to doc tools and doc tests)
    exact: str = ""  #: "python": judged by `docsonly` on the parse tree, not on text
    string_markers: tuple[str, ...] = ()  #: text that may open a multi-line string


_C_LIKE = {
    "line": ("//",),
    "block": (("/*", "*/"),),
    "doc": ("///", "//!", "/**", "/*!"),
    "string_markers": ("`", 'R"', 'r#"', 'r"', '"""'),
}

SYNTAXES: tuple[Syntax, ...] = (
    Syntax("python", (".py", ".pyi"), line=("#",), exact="python"),
    Syntax("c-cpp", (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"), **_C_LIKE),
    Syntax("rust", (".rs",), **_C_LIKE),
    Syntax("go", (".go",), **_C_LIKE),
    Syntax("javascript", (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts"), **_C_LIKE),
    Syntax("jvm-dotnet", (".java", ".kt", ".kts", ".scala", ".cs", ".swift"), **_C_LIKE),
)

#: A comment a tool reads, in any language: lint and type-check suppressions, formatter switches,
#: compiler and build directives, encoding cookies, bundler and coverage hints.
DIRECTIVE = re.compile(
    r"noqa|type:|pragma|pylint|nosec|fmt:|isort:|ruff:|mypy:|pyright:|coding[:=]|flake8|bandit"
    r"|nolint|eslint|prettier|clang-|cppcheck|rustfmt|clippy|go:|\+build|@ts-|@flow|jshint"
    r"|istanbul|c8 |webpack|sourceMappingURL|#\s*(?:include|define|if|region)|safety:|lint",
    re.IGNORECASE,
)


def syntax_for(path: str) -> Syntax | None:
    """The descriptor of ``path``'s language, or None (= code the tier knows nothing about)."""
    low = path.lower()
    for syn in SYNTAXES:
        if low.endswith(syn.suffixes):
            return syn
    return None


def _may_hold_multiline_string(text: str, syn: Syntax) -> bool:
    """Whether a comment-looking line of ``text`` could sit inside a string: a marker that opens
    a multi-line string, or an odd number of double quotes on a line (an open string, or a
    quote character literal)."""
    if any(m in text for m in syn.string_markers):
        return True
    return any(line.replace('\\"', "").count('"') % 2 for line in text.splitlines())


def _line_kind(s: str, syn: Syntax) -> tuple[str, tuple[str, str] | None]:
    """How the stripped line ``s`` starts: ("blank" | "plain" | "doc" | "code", the block comment
    (open, close) it opens that is still open at its end, or None)."""
    if not s:
        return "blank", None
    for p in syn.line:
        if s.startswith(p):
            return (
                "doc" if any(s.startswith(d) for d in syn.doc if d.startswith(p)) else "plain"
            ), None
    for o, c in syn.block:
        if s.startswith(o):
            doc = any(s.startswith(d) for d in syn.doc if d.startswith(o)) and s != o + c
            closed = s.endswith(c) and len(s) >= len(o) + len(c)
            return ("doc" if doc else "plain"), (None if closed else (o, c))
    return "code", None


def _classify(lines: list[str], syn: Syntax) -> list[tuple[str, str]]:
    """Each line as (kind, text): "blank", "plain" or "doc" (a whole-line comment) or "code"."""
    out: list[tuple[str, str]] = []
    open_block: tuple[str, str] | None = None
    block_kind = "plain"
    for raw in lines:
        s = raw.strip()
        if open_block is None:
            kind, open_block = _line_kind(s, syn)
            block_kind = kind
            out.append((kind, raw))
            continue
        closer = open_block[1]
        if s.endswith(closer):
            out.append((block_kind, raw))
            open_block = None
        elif closer in s:  # code follows the close: the whole line is untrusted
            out.append(("code", raw))
            open_block = None
        else:
            out.append((block_kind, raw))
    if open_block is not None:  # an unclosed block comment: nothing about the file is judged
        return [("code", ln) for ln in lines]
    return out


def _residue(rows: list[tuple[str, str]], drop: set[str]) -> list[str]:
    return [text for kind, text in rows if kind not in drop and kind != "blank"]


def _directives(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The directive comments, each with the next code line it sits above."""
    found: list[tuple[str, str]] = []
    pending: list[str] = []
    for kind, text in rows:
        if kind in ("plain", "doc") and DIRECTIVE.search(text):
            pending.append(text.strip())
        elif kind == "code":
            found.extend((c, text.strip()) for c in pending)
            pending = []
    found.extend((c, "") for c in pending)
    return found


def text_kind(before: str, after: str, syn: Syntax) -> str:
    """ "comment" when ``before`` and ``after`` differ only in blank lines and plain whole-line
    comments, "docstring" when doc comments differ too, else "" (anything else, or anything the
    rule cannot read, is behaviour)."""
    if syn.exact or (not syn.line and not syn.block):
        return ""
    if _may_hold_multiline_string(before, syn) or _may_hold_multiline_string(after, syn):
        return ""
    one = _classify(before.splitlines(), syn)
    two = _classify(after.splitlines(), syn)
    if _directives(one) != _directives(two):
        return ""
    if _residue(one, {"plain"}) == _residue(two, {"plain"}):
        return "comment"
    if _residue(one, {"plain", "doc"}) == _residue(two, {"plain", "doc"}):
        return "docstring"
    return ""
