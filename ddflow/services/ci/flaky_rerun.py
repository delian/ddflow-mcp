"""Which failures of a whole-suite run are flaky: they pass by themselves at the same commit.

The operator's rule (Q279ed96390): a flaky test is one that passes twice alone; at most
`[ci].full_suite_flaky_max` of them still let the merges settle. A test that fails again, together or
alone, is a real failure. The runs are bounded: one of all the failing tests together, then two of
each test that passed there, and none of those when they are already more than the limit.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .alone import Look, Spent

#: How often a test must pass alone.
PASSES = 2


@dataclass(frozen=True)
class Rerun:
    """The failing tests that failed again, the flaky ones (each seen to pass twice alone), and why nothing may settle ("" when
    something may)."""

    again: tuple[str, ...] = ()
    flaky: tuple[str, ...] = ()
    why: str = ""


def runs_needed(limit: int) -> int:
    """The most test runs `rerun` makes: the first may need a second, looser one, as may each."""
    return 2 + 2 * PASSES * max(limit, 0)


def rerun(tree: Path, failing: Sequence[str], look: Look, limit: int) -> Rerun:
    """Judge ``failing`` in ``tree``, the commit the whole suite ran at."""
    try:
        return _judge(tree, failing, look, limit)
    except Spent as spent:
        return Rerun(why=f"the failing tests could not be told from flaky ones: {spent}")


def _judge(tree: Path, failing: Sequence[str], look: Look, limit: int) -> Rerun:
    first = look(tree, failing)
    silent = [i for i in failing if i not in first.passed and i not in first.failed]
    lost = first.why or (f"no answer for {', '.join(silent)}" if silent else "")
    if lost:
        return Rerun(why=f"the failing tests could not be run again: {lost}")
    maybe = [i for i in failing if i in first.passed]
    again = [i for i in failing if i in first.failed]
    if len(maybe) > limit:
        return Rerun(
            tuple(again),
            (),  # named in the reason only: none was seen to pass twice alone
            f"{len(maybe)} failing test(s) passed when run again, more than "
            f"[ci].full_suite_flaky_max = {limit} allows: {', '.join(maybe)}",
        )
    flaky: list[str] = []
    for one in maybe:
        for _ in range(PASSES):
            seen = look(tree, [one])
            if one in seen.failed:
                again.append(one)
                break
            if one not in seen.passed:  # no answer, or not there: that is no pass
                lost = seen.why or "it was not found"
                why = f"{one} could not be run alone: {lost}"
                return Rerun(tuple(again), tuple(flaky), why)
        else:
            flaky.append(one)
    return Rerun(tuple(i for i in failing if i in again), tuple(flaky))
