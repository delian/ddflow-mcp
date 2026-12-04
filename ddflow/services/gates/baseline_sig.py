"""A failing test's failure text for the baseline-red comparison (B17ded97c5f).

Usually the reason its FAILED line gave. When pytest CUT that reason (an ellipsis in a repr list)
it proves nothing, so the whole message lines its failure section printed (`failed_details`) stand
in for it, less the cut repr itself: what is left is a headline and one line per offender, which
`baseline_red._subset_lines` compares as a multiset. Without such lines the cut reason is kept and
compares conservatively (different)."""

from __future__ import annotations

from typing import Any

_ELLIPSIS = "..."
#: A headline and at least one offender line.
_MIN_LINES = 2


def _cut_repr(line: str) -> bool:
    """Is ``line`` an assertion's repr of a container that was cut (``assert not ['a...']``)?"""
    return line.startswith("assert ") and _ELLIPSIS in line and any(c in line for c in "[{(")


def failure_sig(ev: dict[str, Any], test_id: str) -> str:
    """``test_id``'s failure text in the evidence ``ev`` ("" when it kept none)."""
    reason = (ev.get("failed_reasons") or {}).get(test_id) or ""
    if _ELLIPSIS not in reason:
        return reason
    lines = [x for x in (ev.get("failed_details") or {}).get(test_id) or [] if not _cut_repr(x)]
    return "\n".join(lines) if len(lines) >= _MIN_LINES else reason
