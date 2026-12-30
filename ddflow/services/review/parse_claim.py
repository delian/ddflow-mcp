"""A finding that calls the reviewed Python file broken, tested against the file and the text sent
(Bbed84d670b).

A server can lose parts of the text it is sent; its model then reports the damage as syntax errors in
lines that are whole (R-lan-kimi-lost-text). Of 653 such findings on the log one was true. ddflow
compiles the file as it was reviewed, never runs it, and where it does compile (operator, Q7a64bde510):

* the finding quotes a line of the sent text WITH A PIECE MISSING: the reviewer misread it. The
  finding stays on the record as disproved and does not count (`Finding.malformed`). Its chunk is not
  reviewed, since who reads one line wrongly may miss another: the gate's next reviewer gets it, as
  any chunk that was lost (`retry`);
* any other: it counts as before and carries a note that the file compiles.

The missing piece decides, not the wording: no list of words tells every way to speak of another text
or another version of Python. The one guard on words is for code that is generated or written, whose
template may well stand in the diff in another shape.

Ports and adapters: no IO here. The caller hands in how a file's reviewed text is read.
"""

from __future__ import annotations

import re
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
    r"|(?:invalid|not valid|not legal) Python|invalid (?:Python )?syntax"
)
_SENTENCE = re.compile(r"(?<=[.;])\s+(?=[A-Z`])")
_WRITTEN = re.compile(r"\b(?:generat|emit|render|writ(?:es?|ing|ten)\b|overwrit)", re.I)
_QUOTED = re.compile(r"```(?:\w+\n)?(.+?)```|``\s?(.+?)\s?``|`([^`]+)`", re.S)
#: A quote that only names something, `count()`, is no line of code.
_NAME = re.compile(r"[\w.]+(?:\(\))?")
#: The least a quote must hold to say which line it is, the least of it on either side of the gap (or
#: the marker of the next line of the diff), and the most that may be missing.
_ENOUGH, _END, _PIECE = 12, 3, 40


def _solid(text: str) -> str:
    return re.sub(r"\s+", "", text)


def missing_piece(quote: str, sent: str) -> str:
    """What ``quote`` lacks of a stretch of the diff ``sent``, when that is one piece from its middle;
    "" when the quote is whole or is of something else. White space does not count."""
    quote = _solid(re.sub(r"^[+-] ?", "", quote.strip()))
    texts = [_solid(sent), _solid(re.sub(r"(?m)^[+ -]", "", sent))]  # with its markers, and without
    if len(quote) < _ENOUGH or _NAME.fullmatch(quote) or any(quote in text for text in texts):
        return ""
    for text in texts:
        for cut in range(1, len(quote)):
            before, after = quote[:cut], quote[cut:]
            if len(before) < _END or (len(after) < _END and after not in "+-"):
                continue
            gap = f"{re.escape(before)}(.{{1,{_PIECE}}}?){re.escape(after)}"
            if found := re.search(gap, text):
                return found[1]
    return ""


def _claimed(detail: str) -> list[str]:
    """The code quoted in the sentences of ``detail`` that call something broken."""
    said = [part for part in _SENTENCE.split(detail) if _CLAIM.search(part)]
    return ["".join(groups) for part in said for groups in _QUOTED.findall(part)]


def compiles(path: str, source: Callable[[str], bytes | None]) -> bool:
    """Whether the Python file ``path``, as it was reviewed, is known to compile. It is not run."""
    text = source(path) if path.endswith(".py") else None
    if text is None:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(text, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def tested(finding: Finding, sent: str, source: Callable[[str], bytes | None]) -> bool:
    """Mark ``finding`` when it is disproved, or note on it that its file compiles. Whether the
    reviewer misread ``sent``, the diff it was given."""
    path = finding.location.split(":", 1)[0].strip()
    if finding.malformed or not _CLAIM.search(finding.detail) or not compiles(path, source):
        return False
    said = f"{path} compiles as it was reviewed"
    if not _WRITTEN.search(_QUOTED.sub(" ", finding.detail)):
        for quote in _claimed(finding.detail):
            if piece := missing_piece(quote, sent):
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
