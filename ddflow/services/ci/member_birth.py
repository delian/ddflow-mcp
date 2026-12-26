"""Failing tests that were added inside the searched range (B58aa26bce9).

The member search reads a tree without the failing test as passing. That is right for asking which
change is needed for the failure, and wrong for clearing one: with the merge that added the test left
out, every other merge "passes", the one that broke the test included. So the search starts where the
tests exist (`born_at`), and a pass of a tree without them clears nobody (`cleared_blind`).

``probes`` is `member_probe._Probes`: it builds the trees, asks ``present`` and counts the runs.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _has(probes: Any, chosen: tuple[int, ...], ids: Sequence[str]) -> bool | None:
    """Whether the tree of ``chosen`` holds every one of ``ids``; None when it cannot be told."""
    with probes._tree(chosen) as tree:
        return None if tree is None else probes.present(tree, list(ids))


def born_at(probes: Any, count: int, ids: Sequence[str]) -> int | None:
    """How many changes of the range must be in, in landing order, before all ``ids`` exist: 0 when
    the commit before the range has them, None when it cannot be told (or they never do)."""
    if probes.present is None:
        return None
    at_base = _has(probes, (), ids)
    if at_base is not False:
        return 0 if at_base else None
    absent, there = 0, count
    if _has(probes, tuple(range(count)), ids) is not True:
        return None
    while there - absent > 1:
        mid = (absent + there) // 2
        got = _has(probes, tuple(range(mid)), ids)
        if got is None:
            return None
        absent, there = (absent, mid) if got else (mid, there)
    return there


def cleared_blind(probes: Any, count: int, found: Sequence[int]) -> str:
    """A failing test the others were cleared of on a tree that does not hold it, although it passed
    when it was added: something after it broke it, and that tree cannot say what. "" for none. A
    test that failed from the start needs nothing after it to fail, so it clears the later ones."""
    rest = tuple(i for i in range(count) if i not in found)
    if probes.present is None or not rest:  # nobody is cleared, so nobody is cleared blindly
        return ""
    for one in probes.failing:
        if _has(probes, rest, [one]) is True:
            continue
        born = born_at(probes, count, [one])
        if born is None:
            return one
        if born and probes.stable_at(tuple(range(born)), one) is not False:
            return one
    return ""
