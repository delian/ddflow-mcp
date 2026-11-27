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
#: A command that was run: a test runner, a script, a build or a ddflow/git/search call.
_COMMAND = re.compile(
    r"(?:^|[\s`(])(?:pytest|uv run|python|make|ddflow|git|grep|rg|ruff|bandit|tox|npm|cargo|go test)\b"
    r"|(?:^|\s)\./\S+"
    r"|\bran (?:the |all |every |both )?(?:\w+ )?(?:suite|tests?)\b"  # "ran the suite twice: ..."
)


def _refutable(probe: str) -> bool:
    """Can a REFUTATION be checked later (Be259c1167a): it names a test, a file path or a commit
    sha, or the command that was run. Unlike `_checkable` there is no word-count allowance: a
    refutation can pass a gate, and "not true", "ran it: x" or "n/a" name nothing to re-run."""
    text = probe.strip()
    return bool(
        _NODE.search(text)
        or _BARE_TEST.search(text)
        or _PY_PATH.search(text)
        or _FILE.search(text)
        or _SHA.search(text)
        or _COMMAND.search(text)
    )
