"""A finding that calls the reviewed Python file broken, tested against the file and the text sent
(Bbed84d670b).

A server can lose parts of the text it is sent; its model then reports the damage as syntax errors in
lines that are whole (R-lan-kimi-lost-text). Of 653 such findings on the log one was true. ddflow
compiles the file as it was reviewed, never runs it, and where it does compile (operator, Q7a64bde510):

* the finding quotes a line of the sent text, and of the file's own code, WITH A PIECE MISSING: the
  reviewer misread it. The finding stays on the record as disproved and does not count
  (`Finding.malformed`). Its chunk is not reviewed, since who reads one line wrongly may miss another:
  the gate's next reviewer gets it, as any chunk that was lost (`retry`);
* any other: it counts as before and carries a note that the file compiles.

The missing piece decides, not the wording: no list of words tells every way to speak of another text.
Code that the file generates stands in it as a string, or in another file, so a line found there, or in
a comment, is no evidence. A finding that speaks of a version of Python always counts: ddflow compiles with
the one it runs on, and older ones are supported (Q6a6d8b5778).

Ports and adapters: no IO here. The caller hands in how a file's reviewed text is read.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
import warnings
from collections.abc import Callable
from typing import Any

from .model import Finding

#: How the reason of a finding set aside here begins.
DISPROVED = "disproved"
#: Why the chunk is not reviewed.
MISREAD = "the reviewer misread it: it quotes a line of it with a piece missing"

#: Something is called broken, or loading it fails with such an error; not a list of errors caught.
_CLAIM = re.compile(
    r"(?:rais\w+|fail\w*(?: \w+){0,4} with|produc\w+|is|caus\w+)(?: \w+){0,3} "
    r"`{0,2}(?:SyntaxError|IndentationError)|syntactically (?:invalid|malformed|incomplete)"
    r"|(?:invalid|not valid|not legal) Python|invalid (?:Python )?syntax",
    re.I,
)
#: It speaks of a version of Python: right or wrong, that the file compiles on this one shows nothing.
_VERSION = re.compile(
    r"\bPython [23]\b|\b(?:python|py) ?3\.?\d+|(?<![\w.])[23]\.\d+\b|\bPEP[ -]?\d|requires-python"
    r"|\b(?:old|new|earli|lat)(?:er|est)\b|\bversions?\b|\binterpreters?\b",
    re.I,
)
_SENTENCE = re.compile(r"(?<=[.;])\s+(?=[A-Z`])")
_QUOTED = re.compile(r"```(?:\w+\n)?(.+?)```|``\s?(.+?)\s?``|`([^`]+)`", re.S)
#: A quote that only names something, `count()`, is no line of code.
_NAME = re.compile(r"[\w.]+(?:\(\))?")
#: The least a quote must hold to say which line it is, the least of it on either side of the gap (or
#: the marker of the next line of the diff), and the most that may be missing.
_ENOUGH, _END, _PIECE = 12, 3, 40
_MARK = "\x01"  # stands for the marker of a line of the diff, so that it is no plus sign


def _solid(text: str) -> str:
    return re.sub(r"\s+", "", text)


def missing_piece(quote: str, sent: str) -> tuple[str, str]:
    """(what ``quote`` lacks, the whole stretch of the diff ``sent`` it was read from), when that is one
    piece from its middle; two empty texts when the quote is whole or is of something else. White
    space does not count."""
    quote = _solid(re.sub(r"^[+-] ?", "", quote.strip()))
    # without the markers of the diff, and with one a quote may have run into: `and+`
    texts = [_solid(re.sub(r"(?m)^[+ -]", mark, sent)) for mark in ("", _MARK)]
    if len(quote) < _ENOUGH or _NAME.fullmatch(quote) or any(quote in text for text in texts):
        return "", ""
    for text in texts:
        for cut in range(_END, len(quote)):
            before, after = quote[:cut], quote[cut:]
            if len(after) < _END and after != "+":
                continue
            gap = f"{re.escape(before)}(.{{1,{_PIECE}}}?){re.escape(after)}"
            if found := re.search(gap.replace(r"\+", f"[+{_MARK}]"), text):
                return found[1].replace(_MARK, ""), found[0].replace(_MARK, "")
    return "", ""


def _claimed(detail: str) -> list[str]:
    """The code quoted in the sentences of ``detail`` that call something broken."""
    said = [part for part in _SENTENCE.split(detail) if _CLAIM.search(part)]
    return ["".join(groups) for part in said for groups in _QUOTED.findall(part)]


def texts_in(path: str, text: bytes | None) -> list[str] | None:
    """The string literals of the Python file ``path`` and its comments as one text; None when it is not
    known to compile. It is not run."""
    if text is None or not path.endswith(".py"):
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text, path)
            compile(tree, path, "exec", dont_inherit=True)
            tokens = list(tokenize.tokenize(io.BytesIO(text).readline))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    # not `ast.get_source_segment`: it cuts the whole file into lines for each literal
    lines = text.splitlines(keepends=True)
    found = [n for n in ast.walk(tree) if isinstance(n, ast.Constant | ast.JoinedStr)]
    comments = "".join(t.string for t in tokens if t.type == tokenize.COMMENT)
    return [comments, *(_segment(lines, n).decode("utf-8", "replace") for n in found)]


def _segment(lines: list[bytes], node: ast.expr) -> bytes:
    first, last = node.lineno - 1, node.end_lineno - 1
    if first == last:
        return lines[first][node.col_offset : node.end_col_offset]
    ends = lines[first][node.col_offset :], lines[last][: node.end_col_offset]
    return ends[0] + b"".join(lines[first + 1 : last]) + ends[1]


def tested(finding: Finding, sent: str, source: Callable[[str], bytes | None]) -> bool:
    """Mark ``finding`` when it is disproved, or note on it that its file compiles. Whether the
    reviewer misread ``sent``, the diff it was given."""
    path = finding.location.split(":", 1)[0].strip()
    if finding.malformed or not _CLAIM.search(finding.detail):
        return False
    text = source(path)
    no_code = texts_in(path, text)
    if no_code is None:
        return False
    here = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    said = f"{path} compiles as it was reviewed, on {here}"
    code, others = _solid(text.decode("utf-8", "replace")), [_solid(one) for one in no_code]
    for quote in () if _VERSION.search(finding.detail) else _claimed(finding.detail):
        piece, line = missing_piece(quote, sent)
        if line and line in code and not any(line in one for one in others):
            finding.malformed = f"{DISPROVED}: {said}; the quoted line lacks {piece!r}"
            return True
    finding.detail = f"(ddflow: {said}.) {finding.detail}"
    return False


def set_aside(res: Any, chunks: list[str], files: list[list[str]], source: Callable) -> None:
    """`tested` for every finding of ``res`` and take the chunks that were misread back as not reviewed.
    ``chunks`` and ``files``: the text and the files of each, chunk 1 first."""
    misread = {f.chunk for f in res.findings if tested(f, chunks[f.chunk - 1], source)}
    for n in sorted(misread & set(res.reviewed)):
        res.reviewed.remove(n)
        res.chunks_reviewed -= 1
        res.unreviewed.append({"chunk": n, "files": list(files[n - 1]), "reason": MISREAD})


def label(malformed: str) -> str:
    """What a finding that does not count is called."""
    return DISPROVED if malformed.startswith(DISPROVED) else "malformed"
