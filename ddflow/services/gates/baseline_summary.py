"""The summary a baseline-red bug is filed with, as a contract both ways (B1f7c53e77e).

`api.gate_baseline` files a bug tagged ``baseline-red`` whose summary names the failing test
ids; the periodic obsolete-bug pass (`api.roadmap_obsolete`) reads those ids back to recheck
them on the base. One module writes and reads the text, so a change to the wording cannot
silently leave the reader finding nothing. PURE: strings in, strings out.
"""

from __future__ import annotations

_HEAD = " is red: "
_TAIL = " fail on it as well as in "


def summary_text(base: str, sha: str, ids: list[str], item: str, gate: str) -> str:
    """``main (e2a63532) is red: <ids> fail on it as well as in <item>'s <gate> gate
    (baseline-red)``."""
    return f"{base} ({sha[:8]}){_HEAD}{', '.join(ids)}{_TAIL}{item}'s {gate} gate (baseline-red)"


def ids_of_summary(summary: str) -> list[str]:
    """The test ids `summary_text` wrote, in order; [] for a summary it did not write.

    Ids are joined by ``", "``; a piece without ``::`` belongs to the id before it (a
    parametrised id whose parameter holds a comma), so such an id is never split."""
    if not isinstance(summary, str):
        return []
    head, sep, rest = summary.partition(_HEAD)
    listed, tail_sep, _rest = rest.partition(_TAIL)
    if not (head and sep and tail_sep and listed.strip()):
        return []
    ids: list[str] = []
    for piece in listed.split(", "):
        if "::" in piece or not ids:
            ids.append(piece)
        else:
            ids[-1] = f"{ids[-1]}, {piece}"
    return [i.strip() for i in ids if "::" in i and i.strip()]
