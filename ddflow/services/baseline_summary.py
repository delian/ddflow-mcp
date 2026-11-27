"""The summary a baseline-red bug is filed with, as a contract both ways (B1f7c53e77e).

`api.gate_baseline` files a bug tagged ``baseline-red`` whose summary names the failing test
ids (and records them, with the base, as `bug.found` fields: B1e7a0c907f); the periodic
obsolete-bug pass (`api.roadmap_obsolete`) prefers those fields and reads the summary back only
for a bug filed before them. One module writes and reads the text, so a change to the wording cannot
silently leave the reader finding nothing. PURE: strings in, strings out.
"""

from __future__ import annotations

import re

#: The tag a baseline-red bug is filed with (`api.gate_baseline`); readers match it.
TAG = "baseline-red"
_HEAD = " is red: "
_TAIL = " fail on it as well as in "


def summary_text(base: str, sha: str, ids: list[str], item: str, gate: str) -> str:
    """``main (e2a63532) is red: <ids> fail on it as well as in <item>'s <gate> gate
    (baseline-red)``."""
    return f"{base} ({sha[:8]}){_HEAD}{', '.join(ids)}{_TAIL}{item}'s {gate} gate (baseline-red)"


#: Where one id ends and the next begins when brackets cannot tell: ``", "`` followed by a test
#: file path (every pytest node id starts with one).
_NEXT_ID = re.compile(r", (?=[\w./-]+\.py(?:::|, |$))")


def _by_brackets(listed: str) -> list[str] | None:
    """``listed`` cut at each ``", "`` that is outside square brackets AND followed by a test
    path (`_NEXT_ID`): a comma inside a parameter, a subtest message or after a stray bracket
    stays in its id. None when the brackets do not balance and the depth cannot be trusted."""
    pieces: list[str] = []
    depth = start = 0
    for i, ch in enumerate(listed):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0 and _NEXT_ID.match(listed, i):
            pieces.append(listed[start:i])
            start = i + 2
    if depth:
        return None
    pieces.append(listed[start:])
    return pieces


def _split(listed: str) -> list[str]:
    """The ids of ``listed``: by bracket depth (a parameter holding ``", path.py::x"`` stays
    whole), else -- unbalanced brackets -- at each ``", "`` a test path follows."""
    whole = _by_brackets(listed)
    return whole if whole is not None else _NEXT_ID.split(listed)


def base_of_summary(summary: str) -> str:
    """The base branch `summary_text` named (``main`` of ``main (e2a63532) is red: ...``), or
    "" for a summary it did not write."""
    if not isinstance(summary, str) or _HEAD not in summary:
        return ""
    head = summary.partition(_HEAD)[0]
    base, sep, rest = head.rpartition(" (")
    return base.strip() if sep and rest.endswith(")") and base.strip() else ""


def ids_of_summary(summary: str) -> list[str]:
    """The test ids `summary_text` wrote, in order; [] for a summary it did not write.

    An id is a pytest node id (``path::name``, parameters kept whole) or a test file
    (``tests/test_mod.py``, as a collection error names it)."""
    if not isinstance(summary, str):
        return []
    head, sep, rest = summary.partition(_HEAD)
    listed, tail_sep, _rest = rest.partition(_TAIL)
    if not (head and sep and tail_sep and listed.strip()):
        return []
    ids = [p.strip() for p in _split(listed)]
    return [i for i in ids if "::" in i or i.endswith(".py")]
