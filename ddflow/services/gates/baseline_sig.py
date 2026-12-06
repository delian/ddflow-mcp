"""A failing test's failure text for the baseline-red comparison (B17ded97c5f).

Usually the reason its FAILED line gave. When pytest CUT that reason (an ellipsis in a repr list)
it proves nothing, so the whole message lines its failure section printed (`failed_details`) stand
in for it, less the assertion's own repr line: what is left is a headline and one line per offender, which
`baseline_red._subset_lines` compares as a multiset. Without such lines the cut reason is kept and
compares conservatively (different)."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

_ELLIPSIS = "..."
#: A headline and at least one offender line.
_MIN_LINES = 2


def is_container_repr(line: str) -> bool:
    """Is ``line`` pytest's ``assert not [...]`` explanation of a container (cut or whole)?"""
    return line.startswith(("assert not [", "assert not {", "assert not ("))


_TAIL = re.compile(
    r"^(?:,? ?\.\.\.)?(?:,?[\]})]|,\))?(?: = .*)?$"
)  # nothing, or the cut, then a `+ where` rest
_ITEM = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"")


def _echo(line: str) -> bool:
    """Is ``line`` a repr of a container pytest echoes: the ``assert not [...]`` line, or an
    explanation line (``+  where [...] = f()``) that holds one?"""
    return is_container_repr(line) or (line.startswith("+") and any(c in line for c in "[{("))


def _items(line: str) -> list[str]:
    """The quoted items of the container ``line`` echoes, or [] unless they are read LOSSLESSLY:
    after the bracket only quoted items, one ``, `` between them, and at most a trailing cut
    (an ellipsis) -- an unquoted or unparsed element anywhere before it proves nothing. An item
    holding an ellipsis is the cut itself and is not one."""
    start = min((line.find(c) for c in "[{(" if c in line), default=-1)
    body, found, pos = line[start + 1 :] if start >= 0 else "", [], 0
    for m in _ITEM.finditer(body):
        if body[pos : m.start()] != (", " if found else ""):
            return []
        item = m.group(1) if m.group(1) is not None else m.group(2)
        if _ELLIPSIS in item:
            break
        found.append(item)
        pos = m.end()
    else:
        tail = body[pos:]
        if not _TAIL.match(tail):
            return []
    return found


def _covered(items: list[str], lines: Counter[str]) -> bool:
    """Does every non-empty item of an echo equal a whole line of ``lines``, as many times as the
    echo holds it? A container's items are the very lines a test joins into its message
    (``"\\n".join(bad)``), so only an exact line proves one: a path segment, a word inside a longer
    line or an empty item proves nothing, and a repeated offender needs a line per repeat."""
    need = Counter(items)
    return bool(items) and "" not in need and not need - lines


def _without_repr(lines: list[str]) -> list[str]:
    """``lines`` less pytest's echoes of the asserted container (`_echo`), but only an echo whose
    every whole item (at least one, none unquoted) is exactly one of the other lines: such a repr says nothing the
    message lines do not, whereas one holding an item they lack (a manual multi-line raise whose
    last line is itself an offender) is evidence and is kept, so a new offender never hides."""
    echoes = [x for x in lines if _echo(x)]
    rest = Counter(x for x in lines if not _echo(x))
    if (
        lines and ": " in lines[0]
    ):  # `assert not bad, "\\n".join(bad)` prints `AssertionError: <first>`
        rest[lines[0].split(": ", 1)[1]] += 1
    gone = [x for x in echoes if _covered(_items(x), rest)]
    return [x for x in lines if not any(x is g for g in gone)]


def failure_sig(ev: dict[str, Any], test_id: str) -> str:
    """``test_id``'s failure text in the evidence ``ev`` ("" when it kept none)."""
    reason = (ev.get("failed_reasons") or {}).get(test_id) or ""
    if _ELLIPSIS not in reason:
        return reason
    lines = _without_repr(list((ev.get("failed_details") or {}).get(test_id) or []))
    return "\n".join(lines) if len(lines) >= _MIN_LINES else reason


def echo_within(branch: str, base: str) -> bool:
    """Is ``branch`` one WHOLE container repr line (``assert not ['a', 'b']``, never cut) whose items
    are each a distinct-count offender line of the multi-line, detail-backed ``base`` signature
    (headline first)? A branch that improved enough for pytest to print the list whole keeps no
    details (Bf0de4d1bd9); its items are the very lines the base's details hold. The line carries
    no headline, so the base's is not compared: only the items are proven."""
    lines = [x.strip() for x in base.splitlines() if x.strip()]
    one = branch.strip()
    if len(lines) < _MIN_LINES or "\n" in one or _ELLIPSIS in one or not is_container_repr(one):
        return False
    return _covered(_items(one), Counter(lines[1:]))


def uncompared_why(
    ids: list[str],
    known: dict[str, bool],
    before: dict[str, str] | None,
    onbase: dict[str, str] | None,
) -> dict[str, str]:
    """Why each id whose failure text was missing on a side was not compared ({id: reason})."""
    out: dict[str, str] = {}
    for i in ids:
        if (before or {}).get(i) and (onbase or {}).get(i):
            continue
        if not known.get(i):
            out[i] = "passes on the base (or was not measured there): no base failure text"
        elif not (before or {}).get(i):
            out[i] = "no failure text was kept for it on the branch"
        else:
            out[i] = "no failure text was kept for it on the base"
    return out
