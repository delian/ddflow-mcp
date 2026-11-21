"""What settles a failed review gate whose every finding already has a verdict (bug B8243ea43e2).

A round past the cap (a forced one) that re-raises findings already triaged by digest leaves
the gate `failed` with nothing untriaged, so no triage ran after it and nothing settled it.
Only another forced round (an operator approval) was ever named, though a triage of any one
finding settles the gate from the verdicts on record (passed on refutation, or findings fixed;
a moved tree or an unfinished finding still holds it, and the triage says so). Pure: callers
read the gate's counts and rounds; the hint never settles anything itself.
"""

from __future__ import annotations

from collections.abc import Mapping


def settled_by_retriage(
    item: str, gate: str, outcome: str, counts: Mapping[str, int] | None, used: int, cap: int
) -> str:
    """The hint for ``gate`` (recorded ``outcome``, triage ``counts``, ``used`` of ``cap``
    review rounds), or "" when no verdict re-statement would be the next step: the gate is
    not failed, there is no budget (cap 0) or rounds remain (a re-review is then the way), a
    finding has no verdict, or the findings could not be read back."""
    if outcome != "failed" or cap <= 0 or used < cap:
        return ""
    if not counts or counts.get("untriaged") or counts.get("unavailable"):
        return ""
    return (
        f"every finding of {gate} already has a verdict and its review budget is spent "
        f"({used} of {cap} rounds), so a further round would add nothing: re-state one verdict "
        f"(`ddflow review triage {item} --gate {gate} --finding 1 --refuted|--confirmed "
        '--probe "..."`) and the gate settles from the verdicts on record. A confirmed verdict '
        "says the finding is FIXED: fix it first, and the triage names what still holds the gate"
    )
