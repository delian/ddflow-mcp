"""The summary a baseline-red bug is filed with, as a contract both ways (B1f7c53e77e).

`api.gate_baseline` files a bug tagged ``baseline-red`` whose summary names the failing test
ids; the periodic obsolete-bug pass (`api.roadmap_obsolete`) reads those ids back to recheck
them on the base. One module writes and reads the text, so a change to the wording cannot
silently leave the reader finding nothing. PURE: strings in, strings out.
"""

from __future__ import annotations

import re

_HEAD = " is red: "
_TAIL = " fail on it as well as in "


def summary_text(base: str, sha: str, ids: list[str], item: str, gate: str) -> str:
    """``main (e2a63532) is red: <ids> fail on it as well as in <item>'s <gate> gate
    (baseline-red)``."""
    return f"{base} ({sha[:8]}){_HEAD}{', '.join(ids)}{_TAIL}{item}'s {gate} gate (baseline-red)"


#: Where one id ends and the next begins: ``", "`` followed by a test file path (every pytest
#: node id starts with one). A ``", "`` inside a parameter (``test_x[a, b::c]``) is not
#: followed by a path, so that id stays whole, balanced brackets or not.
_NEXT_ID = re.compile(r", (?=[\w./-]+\.py(?:::|, |$))")


def _split(listed: str) -> list[str]:
    return _NEXT_ID.split(listed)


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
