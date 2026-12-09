"""Split from `baseline_red` to keep each module under the size ratchet; `baseline_red` re-exports these names."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from ...config_sections.baseline import DEFAULT_COUNT_PATTERNS
from ..ci.failure_text import normalise as normalise_paths
from .baseline_sig import echo_within

#: The memory address held in an object repr, and only that: `` at 0x...>``. A repr address is
#: the one ``0x`` sequence that is BOTH preceded by `` at `` and followed by the repr's closing
#: ``>``; a hex inside an assertion value (``assert got == 0x10``, ``assert '0x10>' == '0xff>'``)
#: is not. Two runs of one test print a different ``0x...`` for the same object, so an
#: address-only difference is the same failure, not a new offender (B9252d46a4b).
_ADDR = re.compile(r"(?<=\bat )0x[0-9a-f]+(?=>)")


def _norm(text: str) -> str:
    """``text`` with a memory address in an object repr blanked to ``0x`` and the ci tree it ran
    in blanked to ``<tree>`` (GM-ci-path-normalise): a hex inside an assertion value is left
    alone, so a genuine value change still reads as a new offender."""
    return _ADDR.sub("0x", normalise_paths(text))


def _differs(
    test_id: str,
    before: dict[str, str] | None,
    onbase: dict[str, str] | None,
    count_patterns: Sequence[str] = DEFAULT_COUNT_PATTERNS,
) -> bool:
    """Does the failure text the BRANCH showed for ``test_id`` differ from what the base showed?
    A test the base also fails, but with a DIFFERENT full reason text, is a new offender, not
    baseline-red. ``failed_reasons`` now keeps each FAILED reason WHOLE (its summary line is not
    cut), so two reasons that differ only past what the display used to cap to are told apart
    (B-baseline-red-hides-new-cause); a base whose text is unknown never claims a new offender.
    A base text that is ambiguous (the legacy cut shape) is re-measured by ``on_base`` before it
    reaches here, so this comparison is always whole-versus-whole."""
    base = (onbase or {}).get(test_id)
    if not base:
        return False
    branch = (before or {}).get(test_id)
    if not branch:
        return False
    return not (
        _same_failure(branch, base)
        or _subset_lines(branch, base, count_patterns)
        or echo_within(_norm(branch), _norm(base))
    )


def _count_matcher(pattern: str) -> re.Pattern[str]:
    """Compile the literal pattern with only its decimal placeholders interpreted."""
    decimal = r"[0-9]{1,18}"
    body = re.escape(pattern).replace(r"\{count\}", rf"(?P<count>{decimal})")
    body = body.replace(r"\{total\}", rf"(?P<total>{decimal})")
    return re.compile(rf"{body}(?!\w|\.[0-9])")


def _count_parts(
    head: str, matcher: re.Pattern[str]
) -> tuple[tuple[str | int | None, ...], int] | None:
    """Keep surrounding text exact and compare only the captured numbers numerically."""
    match = matcher.match(head)
    if match is None:
        return None
    parts: list[str | int | None] = []
    previous_end = 0
    for group in range(1, matcher.groups + 1):
        start, end = match.span(group)
        value = None if group == matcher.groupindex["count"] else int(match[group])
        parts.extend((head[previous_end:start], value))
        previous_end = end
    parts.append(head[previous_end:])
    return tuple(parts), int(match["count"])


def _head_shrinks(branch: str, base: str, removed: int, count_patterns: Sequence[str]) -> bool:
    """Recognize an exact headline or a count that stayed the same or dropped with its details."""
    if branch == base:
        return True
    for pattern in count_patterns:
        matcher = _count_matcher(pattern)
        mine, theirs = _count_parts(branch, matcher), _count_parts(base, matcher)
        if mine and theirs and mine[0] == theirs[0]:
            drop = theirs[1] - mine[1]
            if drop == 0 or drop == removed > 0:
                return True
    return False


def _subset_lines(branch: str, base: str, count_patterns: Sequence[str]) -> bool:
    """Is every detail line of the branch's failure text (as a multiset) a line of the base's (paths and
    addresses blanked)? A test that lists offenders one per line and now lists FEWER of the
    base's is improving, so it still reads as failing as on the base (B49da193978). Runner
    agnostic: it only compares sets of lines, so a format it cannot split changes nothing. The
    first line is read as a headline: a text cut down to it alone is an aborted run, not fewer
    offenders, and a bare offender list with no headline stays conservative (different)."""
    mine = [x.strip() for x in _norm(branch).splitlines() if x.strip()]
    theirs = [x.strip() for x in _norm(base).splitlines() if x.strip()]
    if not mine or not theirs:
        return False
    removed = len(theirs) - len(mine)
    if len(mine) == 1 and len(theirs) == 1:
        # One repr line, ``assert not ['a', 'b']`` (B139a31c008); a bare list has no headline.
        return not mine[0].startswith("[") and _list_subset(mine[0], theirs[0], count_patterns)
    # The headline must match (a count may only shrink with the list) and a detail line must remain.
    # Detail lines compare as MULTISETS: each branch line consumes one base line, so a repeated
    # offender needs as many base lines. A list-repr line among them is NOT read as a subset (a
    # retained list also justifying a shrunk one hides a repeated offender): such a text stays
    # conservative (different).
    details = Counter(mine[1:])
    details.pop(mine[0], None)
    return (
        bool(details)
        and not details - Counter(theirs[1:])
        and _head_shrinks(mine[0], theirs[0], removed, count_patterns)
    )


_ITEM = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"")


def _list_parts(line: str) -> tuple[str, str, str] | None:
    """``(before, body, after)`` of a line that is a repr of a list (``assert not ['a', 'b']``):
    the text before the first ``[``, what the brackets hold and what follows the last ``]``."""
    open_, close = line.find("["), line.rfind("]")
    if open_ < 0 or close < open_:
        return None
    return line[:open_], line[open_ + 1 : close].strip(), line[close + 1 :]


def _tokens(body: str) -> list[str] | None:
    """The quoted items of a list body, each as written, or None unless the body is WHOLE: only
    quoted items and separators, none holding an ellipsis (a repr cut by pytest or reprlib)."""
    found = list(_ITEM.finditer(body))
    if not found or any(_ELLIPSIS in m.group(0) for m in found):
        return None
    ends = [0, *(x for m in found for x in m.span())]
    gaps = [body[ends[i] : ends[i + 1]] for i in range(0, len(ends) - 1, 2)] + [body[ends[-1] :]]
    if gaps[0] or gaps[-1] or any(g != ", " for g in gaps[1:-1]):  # one comma between elements
        return None
    return [m.group(0) for m in found]


def _list_removed(branch: str, base: str, count_patterns: Sequence[str]) -> int | None:
    """How many items the branch's repr-of-list line lost against the base's (0 for a cut base),
    or None unless the two read alike apart from the list and the branch's items are a
    non-empty sub-multiset of the base's (an improvement, B139a31c008). Same text around the
    list. A whole base list also needs a number in that text to shrink only by the items
    removed (`_head_shrinks`). A base list that pytest or reprlib CUT (it holds an ellipsis,
    anywhere) cannot be counted, but a branch item among its leading whole elements (`_shown`) is proven; the text before the list must then be equal. A branch list
    that is itself cut proves nothing."""
    a, b = _list_parts(branch), _list_parts(base)
    mine = _tokens(a[1]) if a else None
    if not a or not b or not mine or a[2] != b[2]:
        return None
    theirs = _tokens(b[1])
    if theirs is not None:
        lost = len(theirs) - len(mine)
        ok = not Counter(mine) - Counter(theirs) and _head_shrinks(a[0], b[0], lost, count_patterns)
        return lost if ok else None
    if _ELLIPSIS not in b[1] or a[0] != b[0]:
        return None
    return 0 if not Counter(mine) - Counter(_shown(b[1])) else None


def _shown(body: str) -> list[str]:
    """The quoted items at the start of a CUT list body that are surely whole elements: read
    left to right, each after a ``, `` separator, up to the first item that holds the cut (an
    ellipsis) or the first text that is not a separator. Past the cut pytest's repr has lost
    quotes, so nothing there pairs reliably and none of it is read."""
    out: list[str] = []
    pos = 0
    for m in _ITEM.finditer(body):
        if body[pos : m.start()] != (", " if pos else ""):
            break
        if _ELLIPSIS in m.group(0) or body[m.end() : m.end() + 2] not in (", ", ""):
            break  # the cut, or a literal not followed by a separator (``'a' 'b'`` is one 'ab')
        out.append(m.group(0))
        pos = m.end()
    return out


def _list_subset(branch: str, base: str, count_patterns: Sequence[str]) -> bool:
    """Is the branch's repr-of-list line an improvement on the base's (`_list_removed`)?"""
    return _list_removed(branch, base, count_patterns) is not None


#: pytest cuts a long repr to a fixed length, ``head...tail`` (`_pytest._io.saferepr._ellipsize`).
_ELLIPSIS = "..."


_RUN = re.compile(r"\.{3,}")


def _cut(text: str) -> tuple[int, int] | None:
    """The span ``(first, last)`` of positions where the first ellipsis of ``text`` may start,
    or None without one. A run of more than three dots is a cut next to a literal dot (the
    head ends in ``.`` or the tail starts with one): the cut is one of its last-three windows."""
    m = _RUN.search(text)
    return (m.start(), m.end() - len(_ELLIPSIS)) if m else None


def _same_failure(branch: str, base: str) -> bool:
    """Whether two failure texts are one failure, tree paths and addresses blanked. pytest
    ellipsizes a long repr by LENGTH (``head...tail``, each a fixed number of characters), and
    the ci tree and the base's scratch tree have paths of different lengths, so the same
    failure is cut at a different place once the paths are blanked. The RAW texts tell that
    from a real change: a cut of one repr sits at the same raw position in both, so the heads
    have the same raw length and so do the tails; only then the blanked head of one must be a
    prefix of the other's and the blanked tail a suffix. Anything else differs: a changed
    visible text is not read as a cut (B710b7cc84f). What the cut hides cannot be compared; the
    few characters one head or tail shows beyond the other's (the root-length difference) are
    the same loss, so a change confined to them is not seen."""
    if _norm(branch) == _norm(base):
        return True
    cuts = [_cut(branch), _cut(base)]
    if None in cuts or len(branch) != len(base):
        return False
    lo, hi = max(c[0] for c in cuts), min(c[1] for c in cuts)  # type: ignore[index]
    if lo > hi:  # no one position is a cut in both
        return False
    k = lo
    head_a, tail_a = _norm(branch[:k]), _norm(branch[k + len(_ELLIPSIS) :])
    head_b, tail_b = _norm(base[:k]), _norm(base[k + len(_ELLIPSIS) :])
    heads = head_a.startswith(head_b) or head_b.startswith(head_a)
    tails = tail_a.endswith(tail_b) or tail_b.endswith(tail_a)
    return heads and tails
