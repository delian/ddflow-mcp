"""What a triage probe must say to be believed (split out of `triaging.py`, which passed the 30k file-size
ratchet when Be259c1167a added the refutation floor): the shapes that name a test, a file, a script run or
a commit, and the two bars built on them -- `_checkable` (a flip of a refuted finding to confirmed,
B9ce0128a19) and `_refutable` (every refutation, Be259c1167a)."""

from __future__ import annotations

import re

_NODE = re.compile(r"[\w./-]+\.py::\S+")


_PY_PATH = re.compile(r"[\w./-]+\.py\b(?:::[\w:.\[\]-]+)?")


_RUN_ARG = re.compile(r"(?:-k\s+|\./|make\s+)\S+")  # an expression or script run, not a test name


_BARE_TEST = re.compile(r"\btest_\w+")


_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_CHECKABLE_WORDS = 3  # a described run ("ran pytest -k expr, it passes") is a command's account


def _checkable(probe: str) -> bool:
    """Can a probe be looked at later: it names a test, a file path or a commit sha, or says what
    was run in at least a few words (B9ce0128a19: ``x`` confirmed four findings; Be259c1167a: ``x``
    refuted one, so every refutation is held to it too)."""
    text = probe.strip()
    return bool(
        _NODE.search(text)
        or _BARE_TEST.search(text)
        or _PY_PATH.search(text)
        or _SHA.search(text)
        or "/" in text
        or len(text.split()) >= _CHECKABLE_WORDS
    )


#: A file path: a directory part and an extension (``n/a`` is not one).
_FILE = re.compile(r"[\w.-]+/[\w./-]*\.\w+")
#: A commit sha in a refutation: letters and digits, so neither a word ("defaced") nor a
#: number (a date) is one.
_COMMIT = re.compile(r"\b(?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{7,40}\b")
#: A span between backticks, on one line.
_QUOTED = re.compile(r"`([^`\n]*)`")


def _quotes_a_command(probe: str) -> bool:
    """Is a command marked in ``probe``: between backticks, with its argument (``make test``)
    or as a path (``./check``). A single quoted word names nothing to run again."""
    return any(
        re.search("[A-Za-z]", span) and (len(span.split()) > 1 or "/" in span)
        for span in _QUOTED.findall(probe)
    )


#: What the refusal asks for.
REFUTATION_FORM = (
    "a test id (tests/test_x.py::test_y), a file path, a commit sha, or the command that ran "
    "with its argument between backticks (in a shell, single-quote the probe so the backticks reach ddflow)"
)


def _refutable(probe: str) -> bool:
    """Can a REFUTATION be checked later (Be259c1167a): it names a test, a file, a commit, or a
    command between backticks (D-refutation-structured-form-2026-11-28). Prose is never read for
    commands, and there is no word-count allowance (unlike `_checkable`): a refutation can pass
    a gate."""
    shapes = (_NODE, _BARE_TEST, _PY_PATH, _FILE, _COMMIT)
    return any(shape.search(probe) for shape in shapes) or _quotes_a_command(probe)
