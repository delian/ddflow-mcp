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


#: A refutation's floor (Be259c1167a): a checkable probe, or at least this many words saying what
#: was run -- a lone word or letter ("x", "p", "ok") shows nothing.
_REFUTATION_WORDS = 2


def _refutable(probe: str) -> bool:
    return _checkable(probe) or len(probe.split()) >= _REFUTATION_WORDS
