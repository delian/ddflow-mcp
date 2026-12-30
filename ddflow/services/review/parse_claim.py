"""A finding that calls the reviewed Python file broken is tested by compiling that file (Bbed84d670b).

A server can lose parts of the text it is sent; its model then reports the damage as syntax errors in
lines that are whole (R-lan-kimi-lost-text). Of 653 such findings on the log one was true. So where
the file compiles, exactly as it was reviewed, the claim is DISPROVED (operator, Q7a64bde510):

* the finding stays on the record with the reason and does not count (`Finding.malformed`);
* its chunk is not reviewed: who reads one line wrongly may miss another. The gate's next reviewer
  gets it, as any chunk that was lost (`retry`).

Only a claim about the located file itself is tested. A finding about code that is generated, written
or given by somebody, about an error that is caught, about another file, or about a case ("if ...",
"on Python 3.11") is left as it is: the file compiles there too, and the finding may well be right. In doubt the finding counts, as before.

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
MISREAD = "the reviewer misread it: it called a file broken that compiles"

_BROKEN = (
    r"syntactically (?:invalid|malformed|incomplete)|(?:invalid|not valid|not legal) Python"
    r"|invalid (?:Python )?syntax"
)
#: Something is called broken, or loading it fails with such an error; not a list of errors caught.
_CLAIM = re.compile(
    r"(?:rais\w+|fail\w*(?: \w+){0,4} with|produc\w+|is|caus\w+)(?: \w+){0,3} "
    rf"`{{0,2}}(?:SyntaxError|IndentationError)|{_BROKEN}"
)
#: Words for another text than the file's own, or for an error that is handled.
_OTHER = re.compile(
    r"\b(?:generat|emit|render|writes?\b|written|writing|embed|templat|interpolat|escap|overwrit"
    r"|heredoc|toml|yaml|json|shell|bash|javascript|exec\(|eval\(|ast\.parse|input|config|user"
    r"|example|docstring|documentation|comment|caught|catch|handled|swallow)",
    re.I,
)
#: Only in some case, or for some version of Python: this one compiling the file shows nothing. A
#: finding about syntax that newer versions brought may be right for the oldest the project supports.
_CASE = re.compile(
    r"\b(?:if|when|whenever|given|unless|suppose|for example|versions?|older|newer|earlier|pre-\d"
    r"|PEP|Python [23]|[23]\.\d+|[ft]-strings?|walrus|assignment expressions?|positional-only"
    r"|match (?:statement|block)s?|type (?:alias|parameter)\w*|generics?|context managers?"
    r"|exception groups?|star\w* expressions?|unparenthesi[sz]ed)\b|except\*",
    re.I,
)
_THE_FILE = re.compile(r"\b(?:the|this|new|whole|test) (?:\w+ ){0,2}(?:module|file)\b", re.I)
_PY_FILE = re.compile(r"[\w./-]+\.py\w?\b", re.I)
_SENTENCE = re.compile(r"(?<=[.;])\s+(?=[A-Z`])")


def _said(text: str) -> str:
    """The reviewer's own words, without the code they quote."""
    return re.sub(r"`[^`]*`", " ", text)


def claimed(finding: Finding) -> str:
    """The path of the Python file that ``finding`` calls broken: the one it is located in; "" when it
    says anything else."""
    path = finding.location.split(":", 1)[0].strip()
    if not path.endswith(".py"):
        return ""
    base, module = path.rsplit("/", 1)[-1], path.removesuffix(".py").replace("/", ".")
    sentences = _SENTENCE.split(" ".join(finding.detail.split()))
    for n, sentence in enumerate(sentences):
        if not _CLAIM.search(sentence) or _CASE.search(_said(sentence)):
            continue
        if _OTHER.search(_said(" ".join(sentences[max(0, n - 1) : n + 1]))):
            continue
        if any(p.rsplit("/", 1)[-1] != base for p in _PY_FILE.findall(sentence)):
            continue  # it names another file: which of them is broken is not for a pattern to say
        named = re.search(
            rf"(?<![\w.])(?:{re.escape(base)}|{re.escape(module)})(?!\.?\w)", sentence
        )
        if named or _THE_FILE.search(sentence) or re.search(_BROKEN, sentence):
            return path
    return ""


def disproof(finding: Finding, source: Callable[[str], bytes | None]) -> str:
    """Why ``finding`` is wrong: it calls a file broken that compiles. "" when it says something else,
    or when the file does not compile or cannot be read. The file is compiled, never run."""
    path = claimed(finding)
    text = source(path) if path else None
    if text is None:
        return ""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(text, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ""
    return f"{DISPROVED}: {path} compiles as it was reviewed"


def set_aside(res: Any, files: list[list[str]], source: Callable[[str], bytes | None]) -> None:
    """Mark the disproved findings of ``res`` and take their chunks back as not reviewed.
    ``files``: the files of each chunk, chunk 1 first."""
    misread = set()
    for finding in res.findings:
        if not finding.malformed and (why := disproof(finding, source)):
            finding.malformed = why
            misread.add(finding.chunk)
    for n in sorted(misread & set(res.reviewed)):
        res.reviewed.remove(n)
        res.chunks_reviewed -= 1
        res.unreviewed.append({"chunk": n, "files": list(files[n - 1]), "reason": MISREAD})


def label(malformed: str) -> str:
    """What a finding that does not count is called."""
    return DISPROVED if malformed.startswith(DISPROVED) else "malformed"
