"""A failing test's failure text for the baseline-red comparison (B17ded97c5f).

Usually the reason its FAILED line gave. When pytest CUT that reason (an ellipsis in a repr list)
it proves nothing, so the whole message lines its failure section printed (`failed_details`) stand
in for it, less the assertion's own repr line: what is left is a headline and one line per offender, which
`baseline_red._subset_lines` compares as a multiset. Without such lines the cut reason is kept and
compares conservatively (different)."""

from __future__ import annotations

from typing import Any

_ELLIPSIS = "..."
#: A headline and at least one offender line.
_MIN_LINES = 2


def is_container_repr(line: str) -> bool:
    """Is ``line`` pytest's ``assert not [...]`` explanation of a container (cut or whole)?"""
    return line.startswith(("assert not [", "assert not {", "assert not ("))


def _without_repr(lines: list[str]) -> list[str]:
    """``lines`` less the assertion's own repr line, the LAST ``assert not [...]`` line (cut or whole):
    pytest prints it after the message, and the message lines already say every item. An
    offender line that merely looks like one, earlier in the list, is kept."""
    return lines[:-1] if lines and is_container_repr(lines[-1]) else lines


def failure_sig(ev: dict[str, Any], test_id: str) -> str:
    """``test_id``'s failure text in the evidence ``ev`` ("" when it kept none)."""
    reason = (ev.get("failed_reasons") or {}).get(test_id) or ""
    if _ELLIPSIS not in reason:
        return reason
    lines = _without_repr(list((ev.get("failed_details") or {}).get(test_id) or []))
    return "\n".join(lines) if len(lines) >= _MIN_LINES else reason
