"""What a member search probed, and how an undecided one says so (GM-deferred-search-undecided-
diagnosable): which subsets could not be built or run, why, and what to do next."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ...config_sections.ci import CiConfig

PASSED = "passed"
FAILED = "failed"
UNBUILDABLE = "unbuildable"
UNRUN = "unrun"
_SAID = {UNBUILDABLE: "could not be built", UNRUN: "could not be run"}
#: A report's bound when the caller passes none: the knob's own default.
REPORT_CHARS = CiConfig().tail_chars
#: The names shown of a subset or a conflict list before "+N".
SHOWN = 3


@dataclass(frozen=True)
class Probe:
    """One probe: the changes put on the base (empty: the base alone) and what came of it."""

    subset: tuple[str, ...]
    outcome: str
    reason: str = ""


def _subset(names: Sequence[str]) -> str:
    if not names:
        return "the commit before the range"
    shown = ", ".join(names[:SHOWN])
    more = f", +{len(names) - SHOWN}" if len(names) > SHOWN else ""
    return f"[{shown}{more}]"


def blocked(probes: Sequence[Probe]) -> list[Probe]:
    """The probes that gave no verdict."""
    return [p for p in probes if p.outcome in _SAID]


def rows(probes: Sequence[Probe], chars: int = REPORT_CHARS) -> list[dict]:
    """The blocked probes as data, one row per outcome and reason with its smallest subset and
    how many probes it stopped; rows stop once their text would pass ``chars``."""
    out: list[dict] = []
    used = 0
    for (outcome, reason), subsets in _groups(probes).items():
        row = {
            "subset": list(min(subsets, key=len)),
            "outcome": outcome,
            "reason": reason,
            "count": len(subsets),
        }
        used += len(str(row))
        if out and used > chars:
            break
        out.append(row)
    return out


def _groups(probes: Sequence[Probe]) -> dict[tuple[str, str], list[tuple[str, ...]]]:
    groups: dict[tuple[str, str], list[tuple[str, ...]]] = {}
    for p in blocked(probes):
        groups.setdefault((p.outcome, p.reason), []).append(p.subset)
    return groups


def _blocked_lines(probes: Sequence[Probe]) -> list[str]:
    """One line per distinct outcome and reason, showing its smallest subset and how many."""
    lines = []
    for (outcome, reason), subsets in _groups(probes).items():
        more = f" (and {len(subsets) - 1} more)" if len(subsets) > 1 else ""
        lines.append(f"{_subset(min(subsets, key=len))}{more} {_SAID[outcome]}: {reason}")
    return lines


def next_step(first_bad: str, failing: Sequence[str], *, stopped: bool, capped: bool) -> str:
    """What to do about a search that gave no verdict; ``stopped``: a probe was blocked."""
    ids = ",".join(failing[:SHOWN])
    if capped:
        return (
            "Next: raise [ci].full_suite_probe_max (or `ddflow bisect --members BASE..HEAD "
            "--max-runs N`), then `ddflow ci deferred --run`."
        )
    if first_bad:
        return (
            f"Next: read the diff of {first_bad} and run {ids} on the commit before and after it; "
            "after a fix `ddflow ci deferred --run` tries again."
        )
    if stopped:
        return (
            f"Next: run {ids} on single merges (`ddflow bisect --members BASE..HEAD`), fix what "
            "blocked the probes above, then `ddflow ci deferred --run`."
        )
    return (
        f"Next: run {ids} on the tested commit; if it passes it is flaky or already fixed, and "
        "`ddflow ci deferred --run` tries again."
    )


def report(
    why: str,
    probes: Sequence[Probe],
    *,
    first_bad: str = "",
    failing: Sequence[str] = (),
    chars: int = REPORT_CHARS,
    capped: bool = False,
) -> str:
    """``why`` with the blocked probes, the change where the prefixes start to fail and the next
    step, at most ``chars`` characters: the next step and the lead stay whole (in a short form
    under a very small bound); the list and then ``why`` are cut."""
    lines = _blocked_lines(probes)
    lead = (
        f"The prefixes turn from passing to failing at {first_bad} (a binary search: a later fix "
        "can hide an earlier failure); this blames nobody."
        if first_bad
        else ""
    )
    tail = " ".join(
        filter(None, (lead, next_step(first_bad, failing, stopped=bool(lines), capped=capped)))
    )
    head = f"{why}."
    if len(tail) > chars // 2:  # a small bound: the short form, never a cut instruction
        short = f"Next: check {first_bad}; " if first_bad else "Next: "
        if len(head) + len(tail) + 2 > chars:
            tail = f"{short}then `ddflow ci deferred --run`."
    head = head[: max(chars - len(tail) - 1, 0)]
    room = chars - len(head) - len(tail) - 2
    shown: list[str] = []
    for i, line in enumerate(lines):
        left = len(lines) - i - 1
        note = len(f"; +{left} more reason(s)") if left else 0
        if len("; ".join([*shown, line])) + note > room:
            break
        shown.append(line)
    middle = "; ".join(shown)
    if len(shown) < len(lines):
        rest = f"+{len(lines) - len(shown)} more reason(s)"
        if not shown and room > len(rest) + 20:
            middle = f"{lines[0][: room - len(rest) - 5]}...; {rest}"
        else:
            middle = "; ".join(filter(None, (middle, rest)))
    if len(middle) > room:  # not even the count fits beside the next step
        middle = ""
    return " ".join(filter(None, (head, middle, tail)))[: max(chars, 0)]
