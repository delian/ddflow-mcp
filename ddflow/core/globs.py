"""One glob semantics for every path pattern ddflow reads (D-unify).

A pattern is read as git reads it: `*` and `?` stop at `/`; `**/` is any leading directories
(none included), a trailing `/**` is everything below; `[...]` is a class (`[!x]` and `[^x]`
negate); a leading `/` anchors. Two named readings differ in ONE thing, whether a pattern
with no `/` is anchored at the root:

* pathspec (the default): `README.md` is the root file -- git's `:(glob)` pathspec, the
  `[enforce]` doc and code globs.
* ``bare_any_depth=True``: `README.md` is that name at any depth -- a `.gitattributes` or
  `.gitignore` line, which is what `[lease] shared_globs`, lesson globs and `[importer]
  archive_globs` are written as.

`inside` (a claim covers a path) and `overlap` (two claims could share a file) are the two
questions the lease conflict detector asks; they are built on the same translator.
"""

from __future__ import annotations

import functools
import json
import re
from fnmatch import fnmatch


def _class_end(pat: str, i: int) -> int:
    """Index of the `]` closing the class opened at ``pat[i]``, or -1 (then `[` is literal).

    A `]` right after `[`, `[!` or `[^` is a MEMBER, as in git and Python: `[]]`, `[^]]`.
    Taken as the closer, it left `[^]` -- an invalid regex that crashed a claim.
    """
    k = i + 1
    if k < len(pat) and pat[k] in "!^":
        k += 1
    if k < len(pat) and pat[k] == "]":
        k += 1
    return pat.find("]", k)


@functools.lru_cache(maxsize=512)
def regex(pattern: str, bare_any_depth: bool = False) -> re.Pattern[str]:
    """``pattern`` as a compiled regex matched against a whole path (``.match``).

    Raises `re.error` for a pattern git would read and Python cannot (a descending class
    range); `match` turns that into "matches only itself".
    """
    anchored = "/" in pattern.rstrip("/") or not bare_any_depth
    pat = pattern.lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(pat):
        # `**` is "any depth" only on a path boundary -- a leading `**/`, a `/**/`, a
        # trailing `/**`; elsewhere it is two plain `*`s, which stop at `/` (gitignore(5)).
        at_start = i == 0 or pat[i - 1] == "/"
        if at_start and pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif at_start and pat.startswith("**", i) and i + 2 == len(pat):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[" and _class_end(pat, i) != -1:
            j = _class_end(pat, i)
            body = pat[i + 1 : j].replace("\\", "\\\\")
            # git negates with `[!...]` as well as `[^...]`; Python knows only `^`.
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body + "]")
            i = j + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out) + r"\Z")


def match(path: str, glob: str, *, bare_any_depth: bool = False) -> bool:
    """Is ``path`` matched by ``glob``? A pattern that cannot be compiled matches only
    itself, never crashes a claim or a commit."""
    if path == glob:
        return True
    try:
        return bool(regex(glob, bare_any_depth).match(path))
    except re.error:
        return False


def under_any(path: str, entries: list[str] | tuple[str, ...]) -> bool:
    """Is ``path`` one of ``entries`` or a file under one that names a directory (`a/b` or
    `a/b/`)? Literal entries only: for glob claims, `inside`."""
    return any(path == e.rstrip("/") or path.startswith(e.rstrip("/") + "/") for e in entries)


def inside(path: str, glob: str) -> bool:
    """Is the concrete ``path`` INSIDE the claim glob ``glob``?

    Not `overlap`, whose literal-prefix rule is right for "could two patterns share a file"
    and wrong here: a staged `a.md` counted as covered by a claim on `a.md.bak`
    (B1997c64c5a). Inside means: the glob itself, a file under a directory glob (`src/a` or
    `src/a/`), an fnmatch match (whose `*` crosses `/`, as the claims written so far
    assume), or -- for a glob with a `/` -- git's match, where a `**/` on a path boundary is
    zero or more directories (`src/**/*.py` covers `src/b.py`).
    """
    if path == glob or path.startswith(glob.rstrip("/") + "/") or fnmatch(path, glob):
        return True
    if "/" not in glob.rstrip("/"):
        return False  # git would match a bare name at any depth; a claim on `a.md` is one file
    return match(path, glob, bare_any_depth=True)


#: Bound of the pure-function memos below. A scheduling pass compares every ready item's globs
#: with every other's (hundreds of thousands of pairs over a few thousand distinct globs), so
#: the same pair recurs; a pair's answer depends on the two strings alone.
_OVERLAP_CACHE = 1 << 17


@functools.lru_cache(maxsize=_OVERLAP_CACHE)
def _literal_prefix(pat: str) -> str:
    """``pat`` up to its first wildcard (``*``, ``?``, or `[`).

    `regex` reads `[` as a character class, so the literal prefix stops there too; reading
    `[` as literal let `src/[ab]x.py` and `src/ax*` read as disjoint (Bebc6fe14a1).
    """
    cut = min((i for i in (pat.find(w) for w in "*?[") if i != -1), default=len(pat))
    return pat[:cut]


@functools.lru_cache(maxsize=_OVERLAP_CACHE)
def overlap(a: str, b: str) -> bool:
    """Do two path patterns plausibly cover a common file?

    Exact match, or a shared literal prefix. Deliberately approximate: computing true
    regular-language intersection of two globs is both hard and beside the point, since the
    answer only decides whether to re-order.

    One pattern matching the other as a literal (`fnmatch`) is not a separate case: a string
    can only match a pattern that begins with the string's own text up to the pattern's first
    wildcard, and that literal head contains no wildcard, so the string's literal prefix
    starts with the pattern's. The prefix rule below already says yes to every such pair
    (checked against the `fnmatch` form on 400,000 random pairs: `tests/test_glob_overlap_prefix.py`),
    and an `fnmatch` per pair was most of the cost of `brief`'s decision and plan passes.
    """
    a, b = a.lstrip("/"), b.lstrip("/")  # a leading `/` anchors; it names no different file
    if a == b:
        return True
    pa = _literal_prefix(a)
    pb = _literal_prefix(b)
    if not pa or not pb:
        return True  # a leading wildcard (`*`, `?`, or `[`) has no literal anchor: assume overlap
    if not (pa.startswith(pb) or pb.startswith(pa)):
        return False
    return not _name_disjoint(a, b) and not _name_disjoint(b, a)


def _name_disjoint(lit: str, pat: str) -> bool:
    """Is ``lit`` a literal file name beside ``pat``, a pattern with a wildcard in its file name
    only (same directory), that the pattern cannot match?

    Only then is the prefix rule's "same directory, so maybe one file" exact: both readings of
    `*` (git's, which stops at `/`, and `inside`'s `fnmatch`) agree on a name with no `/`, and a
    trailing `/` names a directory, which the prefix rule keeps. `.../*lane_io*` and a new
    `.../feature.main-state.toml` share a directory and no file (Bc7c00293d8)."""
    ldir, _, lname = lit.rpartition("/")
    pdir, _, pname = pat.rpartition("/")
    if ldir != pdir or not lname or not pname or any(w in lit for w in "*?["):
        return False
    if not any(w in pname for w in "*?[") or any(w in pdir for w in "*?["):
        return False
    return not match(lname, pname)


def mended(globs: list[str]) -> list[str]:
    """``globs``, or the paths they were before a JSON array was split on its commas and stored in
    pieces (`["a.py"`, `"b.py"]`; B4a4eef7915): such a piece starts with a bracket and would overlap
    every path. Only pieces that make up an array of strings again are put together."""
    if not globs or not globs[0].startswith("[") or not globs[-1].endswith("]"):
        return globs
    try:
        got = json.loads(",".join(globs))
    except ValueError:
        return globs
    whole = isinstance(got, list) and all(isinstance(g, str) for g in got)
    return [g.strip() for g in got if g.strip()] if whole else globs
