"""What a triage probe must say to be believed (split out of `triaging.py`, which passed the 30k file-size
ratchet when Be259c1167a added the refutation floor): the shapes that name a test, a file, a script run or
a commit, and the two bars built on them -- `_checkable` (a flip of a refuted finding to confirmed,
B9ce0128a19) and `_refutable` (every refutation, Be259c1167a)."""

from __future__ import annotations

import re
from collections.abc import Sequence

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
#: What was run without naming its tool: ``./script`` or "ran the suite twice".
_RUN = re.compile(
    r"(?:^|\s)\./\S+|(?<!never )(?<!not )\bran (?:the |all |every |both )?(?:(?!(?:no|none|zero|not)\b)\w+ )?(?:suite|tests?)\b"
)
#: What an argument looks like, as opposed to the next word of a sentence: a flag, a target or
#: path or dotted name, a test, or ``HEAD``.
_ARG = r"(?!v?\d+(?:\.\d+)*(?![\w/:=*]))(?:-{1,2}\w|[\w@-]*[/.:=_*]+[\w/.:=_*-]*\w|HEAD\b)"


#: The script a ``... run`` entry ran: one name, not a word that opens a clause (``it:``).
_SCRIPT = r"\s+[\w@./-]+(?::[\w@./-]+)*(?![\w:@./-])"


def _invokes(text: str, commands: Sequence[str]) -> bool:
    """Does ``text`` show one of ``commands`` being run. An entry of several words ("git show")
    is a run by itself (one ending in "run" needs the name of what it ran); a single word ("make") is one only with an argument after it, so that
    "make sure" and "not a python problem" name nothing."""
    for command in commands:
        words = command.split()
        if not words:
            continue
        body = r"\s+".join(map(re.escape, words))
        if len(words) == 1:
            tail = rf"\s+{_ARG}"
        else:  # `npm run`, `uv run`: a runner is a run only with the name of what it ran
            tail = _SCRIPT if words[-1] == "run" else r"(?![\w-])"
        if re.search(rf"(?:^|[\s`(]){body}{tail}", text):
            return True
    return False


def _refutable(probe: str, commands: Sequence[str]) -> bool:
    """Can a REFUTATION be checked later (Be259c1167a): it names a test, a file path or a commit
    sha, or the command that was run (``commands`` is ``[review].probe_commands``). Unlike
    `_checkable` there is no word-count allowance: a refutation can pass a gate, and "not true",
    "ran it: x" or "n/a" name nothing to re-run."""
    text = probe.strip()
    return bool(
        _NODE.search(text)
        or _BARE_TEST.search(text)
        or _PY_PATH.search(text)
        or _FILE.search(text)
        or _SHA.search(text)
        or _RUN.search(text)
        or _invokes(text, commands)
    )
