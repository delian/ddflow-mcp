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
The descriptors are data, and so is the tool-read list: a project adds its own languages
(`[gates].inert_languages`) and comment directives (`[gates].inert_directives`), or turns the whole
tier down (`[gates].inert_change_tier`), through the config layers (`settings`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace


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
    veto: tuple[str, ...] = ()  #: text that makes a comment code (a cgo preamble): never judged
    single_quotes: bool = False  #: a single quote may open a (multi-line) string too


_C_LIKE = {
    "line": ("//",),
    "block": (("/*", "*/"),),
    "doc": ("///", "//!", "/**", "/*!"),
    "string_markers": ("`", 'R"', 'r"', "r#", "br#", 'br"', '@"', '$@"', '@$"', '"""'),
}

SYNTAXES: tuple[Syntax, ...] = (
    Syntax("python", (".py", ".pyi"), line=("#",), exact="python"),
    Syntax("c-cpp", (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"), **_C_LIKE),
    Syntax("rust", (".rs",), **_C_LIKE),
    Syntax("go", (".go",), veto=('"C"',), **_C_LIKE),
    # JSX text is not comment (`// x` between tags is rendered), and a .js file may hold JSX too:
    # a file with a closing or self-closing tag is never judged.
    Syntax(
        "javascript",
        (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts"),
        veto=("</", "/>"),
        **_C_LIKE,
    ),
    Syntax("jvm-dotnet", (".java", ".kt", ".kts", ".scala", ".cs", ".swift"), **_C_LIKE),
)

#: A comment a tool reads, in any language: lint and type-check suppressions, formatter switches,
#: compiler and build directives, encoding cookies, bundler and coverage hints.
# B-inert-mysql-executable-comment: MySQL executes /*! ... */ rather than discarding it.
DIRECTIVE = re.compile(
    r"/\*!|noqa|output:|test(?:setup|cleanup|output)|(?:/\*|//)\s*(?:globals?|exported)\b|@vitest|@jest|@jsx|<reference|<amd-|type:|pragma|pylint|nosec|fmt:|isort:|ruff:|mypy:|pyright:|coding[:=]|flake8|bandit"
    r"|nolint|eslint|prettier|clang-|cppcheck|rustfmt|clippy|go:|\+build|@ts-|@flow|jshint"
    r"|istanbul|lcov_excl|gcovr_excl|c8 |webpack|sourceMappingURL|#\s*(?:include|define|if|region|line|undef|error|warning)|safety:|scalastyle|noinspection|@formatter|v8 ignore|nosonar|coverage|checkstyle|spotbugs|sonar|codeql|swift-tools|gofmt|staticcheck|lint|(?://|/\*)\s*line\b|/\*:|fall(?:s|ing)?[\s_-]*thr(?:ough|u)|@\w+\s*\{|\$Flow\w+|rubocop|-\*-|typed:"  # `@x {`: JSDoc types
    r"|#\s*[a-z]+(?:_[a-z]+)+:\s*\S+\s*$"  # a magic comment the interpreter reads
    r"|^\s*#!",  # a shebang: the interpreter and its switches
    re.IGNORECASE,
)


#: Text in a doc comment or docstring that a doc tool EXECUTES (doctest prompts, Sphinx doctest
#: directives): editing it can fail a project's ci, so it is never an inert docstring edit.
EXECUTED_EXAMPLE_MARKERS = (">>>", "testcode", "testsetup", "testcleanup", "testoutput", "doctest")


def syntax_for(path: str, syntaxes: tuple[Syntax, ...] = SYNTAXES) -> Syntax | None:
    """The descriptor of ``path``'s language, or None (= code the tier knows nothing about)."""
    low = path.lower()
    for syn in syntaxes:
        if low.endswith(syn.suffixes):
            return syn
    return None


def _splices(text: str) -> bool:
    """Whether a line ends in a backslash: C-like languages join it to the next line before they
    recognise comments, so a comment can swallow the following code line."""
    return "??/" in text or any(line.rstrip().endswith("\\") for line in text.splitlines())


#: Strings of a project's own language with no fixed opener: SQL dollar quoting, a Lua long
#: bracket.
_USER_STRING_PATTERN = re.compile(r"\$(?:[A-Za-z_]\w*)?\$|\[=*\[")


def _may_hold_multiline_string(text: str, syn: Syntax) -> bool:
    """Whether a comment-looking line of ``text`` could sit inside a string: a marker that opens
    a multi-line string, or an odd number of double quotes on a line (an open string, or a
    quote character literal)."""
    if any(m in text for m in syn.string_markers):
        return True
    # `single_quotes` marks a project's descriptor: its string syntax is not known
    if syn.single_quotes and _USER_STRING_PATTERN.search(text):
        return True
    if syn.single_quotes and any(_single_quotes(line) % 2 for line in text.splitlines()):
        return True
    return any(_open_quote(_without_blocks(line, syn)) for line in text.splitlines())


def _single_quotes(line: str) -> int:
    """How many single quotes of ``line`` can open or close a string (escaped ones cannot)."""
    return line.replace("\\\\", "").replace("\\'", "").count("'")


def _without_blocks(line: str, syn: Syntax) -> str:
    """``line`` with its closed block comments cut out: a quote inside one is not a string quote."""
    for o, c in syn.block:
        line = re.sub(re.escape(o) + ".*?" + re.escape(c), "", line)
    return line


def _open_quote(line: str) -> bool:
    """Whether ``line`` holds an odd number of double quotes (escapes and `'"'` literals aside)."""
    return line.replace("\\\\", "").replace('\\"', "").replace("'\"'", "").count('"') % 2 == 1


def _line_kind(s: str, syn: Syntax) -> tuple[str, tuple[str, str] | None]:
    """How the stripped line ``s`` starts: ("blank" | "plain" | "doc" | "code", the block comment
    (open, close) it opens that is still open at its end, or None). A line is a comment only when
    it is nothing but comment: a block opener line holds no other delimiter than, at its very
    end, one closer; anything else is code."""
    if not s:
        return "blank", None
    for p in syn.line:
        if s.startswith(p):
            return (
                "doc" if any(s.startswith(d) for d in syn.doc if d.startswith(p)) else "plain"
            ), None
    for o, c in syn.block:
        if not s.startswith(o):
            continue
        rest = s[len(o) :]
        if o in rest or rest.count(c) > 1 or (c in rest and not rest.endswith(c)):
            return "code", None
        doc = any(s.startswith(d) for d in syn.doc if d.startswith(o)) and s != o + c
        return ("doc" if doc else "plain"), (None if c in rest else (o, c))
    return "code", None


def _classify(lines: list[str], syn: Syntax) -> list[tuple[str, str]]:
    """Each line as (kind, text): "blank", "plain" or "doc" (a whole-line comment) or "code". Any
    line the rule cannot read as pure comment or pure code makes the whole file code."""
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
        o, c = open_block
        if o in s or s.count(c) > 1 or (c in s and not s.endswith(c)):
            return [("code", ln) for ln in lines]  # delimiters mixed with code: unreadable
        out.append((block_kind, raw))
        if c in s:
            open_block = None
    if open_block is not None:  # an unclosed block comment: nothing about the file is judged
        return [("code", ln) for ln in lines]
    return out


def _residue(rows: list[tuple[str, str]], drop: set[str]) -> list[str]:
    return [text for kind, text in rows if kind not in drop and kind != "blank"]


def _directives(
    rows: list[tuple[str, str]], directive: re.Pattern[str] = DIRECTIVE
) -> list[tuple[str, int, int]]:
    """The directive comments, each with how many code lines precede it and how many lines
    separate it from the next code line (a suppression that moved, or lost its target line,
    suppresses something else)."""
    found: list[tuple[str, int, int]] = []
    pending: list[tuple[str, int, int]] = []  # (text, code lines before, line index)
    code = 0
    for i, (kind, text) in enumerate(rows):
        if kind in ("plain", "doc") and directive.search(text):
            pending.append((text.strip(), code, i))
        elif kind == "code":
            found.extend((t, c, i - at) for t, c, at in pending)
            pending = []
            code += 1
    found.extend((t, c, -1) for t, c, _ in pending)
    return found


#: The opener of a doc-comment line, or of a block comment's `*` continuation line.
_DOC_LEADER = re.compile(r"\s*(?:///|//!|/\*\*|/\*!|\*(?!/))")
#: What follows it in a Markdown indented code block: four columns, by spaces or a tab stop.
_INDENT = re.compile(r"(?: {4}| {0,3}\t)\s*\S")


def _indented_code(line: str) -> bool:
    """Whether a doc-comment line holds an indented Markdown code block (rustdoc runs it as a
    doctest). A block-comment line with no leader is judged by its own indentation."""
    lead = _DOC_LEADER.match(line)
    return bool(_INDENT.match(line, lead.end() if lead else 0))


def _unreadable(before: str, after: str, syn: Syntax) -> bool:
    """Whether either text holds something the whole-line rule cannot read safely: a language
    veto (a cgo preamble), a line splice, a possible multi-line string, a unicode escape (Java
    reads those before comments)."""
    for text in (before, after):
        if any(v in text for v in syn.veto) or "\\u" in text or _splices(text):
            return True
        if _may_hold_multiline_string(text, syn):
            return True
    return False


def _block_directives(
    rows: list[tuple[str, str]], syn: Syntax, directive: re.Pattern[str]
) -> list[str]:
    """Each multi-line block comment a tool reads, whole: its continuation lines belong to the
    directive (`/* eslint-disable`, then the rule names on the next line)."""
    found: list[str] = []
    block: list[str] = []
    close = ""
    for kind, text in rows:
        s = text.strip()
        if not close:
            if kind in ("plain", "doc"):
                close = next(
                    (c for o, c in syn.block if s.startswith(o) and c not in s[len(o) :]), ""
                )
                block = [s]
            continue
        block.append(s)
        if close in s:
            whole = "\n".join(block)
            if directive.search(whole):
                found.append(whole)
            close = ""
    return found


def text_kind(before: str, after: str, syn: Syntax, directive: re.Pattern[str] = DIRECTIVE) -> str:
    """ "comment" when ``before`` and ``after`` differ only in plain whole-line comments edited in
    place, "docstring" when doc comments differ too, else "" (anything else, or anything the rule
    cannot read, is behaviour)."""
    if syn.exact or (not syn.line and not syn.block) or _unreadable(before, after, syn):
        return ""
    one = _classify(before.splitlines(), syn)
    two = _classify(after.splitlines(), syn)
    # Edited IN PLACE: the same lines, each of the same kind. Adding, removing or turning a line
    # into a blank or a comment moves code (`__LINE__`, a Go build constraint's blank line).
    if [k for k, _ in one] != [k for k, _ in two] or _directives(one, directive) != _directives(
        two, directive
    ):
        return ""
    if _block_directives(one, syn, directive) != _block_directives(two, syn, directive):
        return ""
    if _residue(one, {"plain", "doc"}) != _residue(two, {"plain", "doc"}):
        return ""
    if _residue(one, {"plain"}) == _residue(two, {"plain"}):
        return "comment"
    docs = " ".join(t for kind, t in one + two if kind == "doc")
    return (
        ""
        if any(m in docs for m in ("```", "~~~", *EXECUTED_EXAMPLE_MARKERS))
        or any(_indented_code(t) for kind, t in one + two if kind == "doc")
        else "docstring"
    )  # an executed example


#: The values of `[gates].inert_change_tier`: "on" (documents, comments, formatting and docstrings
#: change no behaviour), "docs" (documents only; every source edit is code), "python" (the default:
#: the documents and Python format/comment tier as it was before this knob), "off" (no inert tier).
TIERS = ("on", "docs", "python", "off")
#: The tiers a project opts in to: what `on` and `docs` add is not skipped otherwise.
OPTED_IN = ("on", "docs")

#: What a language `[gates].inert_languages` adds may hold as a multi-line string, unless it says.
_USER_STRING_MARKERS = (
    "`", '"""', "'''", 'R"', "<<",
    *(f"%{c}" for c in "qQwWiIrxs{([<|!/^:"),  # Ruby's percent literals
)  # fmt: skip


@dataclass(frozen=True)
class Settings:
    """The trivial tier as a project configured it: which tier applies, the languages it can read
    and the comments a tool reads."""

    tier: str = "python"
    syntaxes: tuple[Syntax, ...] = SYNTAXES
    directive: re.Pattern[str] = DIRECTIVE
    test_paths: tuple[str, ...] = ()  #: `inert_test_paths`: globs that are (`!`: are not) tests


def parse_language(entry: str) -> Syntax | None:
    """One `[gates].inert_languages` entry, `NAME;SUFFIXES;LINE;BLOCK;DOC` (fields after the
    suffixes optional): SUFFIXES, LINE and DOC are comma lists, BLOCK is `OPEN|CLOSE` pairs in a
    comma list. A name with no suffixes withdraws that language (its files become code). Suffixes
    with no comment opener describe files nothing can be judged in: code, even where a built-in
    language claims them. None for an entry that names no language: it is ignored."""
    f = [x.strip() for x in entry.split(";")] + [""] * 5
    name = f[0]
    if not name:
        return None
    cut = lambda x: tuple(i.strip() for i in x.split(",") if i.strip())  # noqa: E731
    block = tuple(
        (a.strip(), b.strip()) for a, _, b in (x.partition("|") for x in cut(f[3])) if a and b
    )
    line = cut(f[2])
    return Syntax(
        name,
        tuple(x.lower() for x in cut(f[1])),
        line=line,
        block=block,
        doc=cut(f[4]),
        string_markers=_USER_STRING_MARKERS,
        single_quotes=True,
    )


def _as_strict_as_built_in(own: Syntax) -> Syntax:
    """A project's descriptor for a suffix a built-in language claims keeps what made that
    language's files unreadable (the cgo preamble, JSX, raw strings): overriding never loosens."""
    base = [b for b in SYNTAXES if set(b.suffixes) & set(own.suffixes)]
    return replace(
        own,
        veto=tuple(v for b in base for v in b.veto),
        string_markers=tuple(
            dict.fromkeys([*own.string_markers, *(m for b in base for m in b.string_markers)])
        ),
    )


def _languages(entries) -> tuple[Syntax, ...]:
    """The built-in descriptors with a project's `inert_languages` entries layered over them."""
    own = [_as_strict_as_built_in(x) for x in map(parse_language, entries) if x]
    withdrawn = {x.name for x in own if not x.suffixes}
    return tuple(x for x in own if x.suffixes) + tuple(
        x for x in SYNTAXES if x.name not in withdrawn
    )


def _strings(value) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(x, str) for x in value)


def _directive_pattern(pats) -> re.Pattern[str] | None:
    """The built-in tool-read pattern plus a project's `inert_directives`, or None when they are
    unusable (not a list of strings, or a pattern that does not compile alone or joined): a
    skipped guard would leave the project believing a tool of its is protected."""
    if not _strings(pats):
        return None
    try:
        return re.compile("|".join([DIRECTIVE.pattern, *(f"(?:{p})" for p in pats)]), re.I)
    except (re.error, OverflowError, RecursionError, ValueError):
        return None


def settings(cfg) -> Settings:
    """The tier settings of ``cfg`` (`[gates].inert_change_tier`, `inert_languages`,
    `inert_directives`, `inert_test_paths`). Anything unreadable falls back to the stricter
    reading: an unknown tier is "off", a malformed language entry is skipped (its files stay
    code), and a list knob that is no list of strings or an unusable directive pattern turns the
    tier off (a skipped guard or a skipped test would be a silent hole)."""
    g = cfg.gates
    lists = _strings(g.inert_languages) and _strings(g.inert_test_paths)
    syntaxes = _languages(g.inert_languages) if lists else SYNTAXES
    directive = _directive_pattern(g.inert_directives)
    if not lists or directive is None or g.inert_change_tier not in TIERS:
        return Settings("off", syntaxes)
    return Settings(g.inert_change_tier, syntaxes, directive, tuple(g.inert_test_paths))
