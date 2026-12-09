"""What settles a failed review gate whose every finding already has a verdict (bug B8243ea43e2).

A round past the cap (a forced one) that re-raises findings already triaged by digest leaves
the gate `failed` with nothing untriaged, so no triage ran after it and nothing settled it.
Only another forced round (an operator approval) was ever named, though a triage of any one
finding settles the gate from the verdicts on record (passed on refutation, or findings fixed;
a moved tree or an unfinished finding still holds it, and the triage says so). Pure: callers
read the gate's counts and rounds; the hint never settles anything itself.

The re-statement settles the gate only while every file changed since that round is one a
CONFIRMED finding cites (its fix; `triaging_settle._movement_is_confirmed_fix`) (bug B0a88bf1afd):
files `[review].triage_ignore_globs` and `doc_globs` exempt (tests, reviewed docs) do not count,
and any other change -- another module, a refuted finding's file -- is content no reviewer saw,
so the triage refuses. The hint says so, and names the routes that settle the gate
then: an operator-approved round (which can settle it), filing each confirmed finding (the triage
probe names the bug or task: the gate stays failed, but merge and complete stop counting those
findings, `failed_review._filed`), or the operator's skip.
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
        '--probe "..." --replace`) and the gate settles from the verdicts on record, as long as every '
        "file changed since that round is one a confirmed finding cites (its fix) or one "
        "[review].triage_ignore_globs or doc_globs exempts (tests, reviewed docs), and a "
        "confirmed verdict means the finding is fixed. Any other changed file (another module, a "
        "refuted finding's file) is unreviewed, and a verdict cannot pass the gate; then: the "
        "operator approves one round "
        f'that re-checks it (`ddflow review {item} --gate {gate} --delta --force --reason "..." '
        "--approval request`), which can settle the gate; or each confirmed finding is filed as a "
        "bug or task and its triage probe says `filed as <id>` (the gate stays failed on its record, "
        "but merge and complete stop counting the filed findings); or the operator waives the "
        "gate (`ddflow gate skip "
        f"{item} {gate} --reason ...`)"
    )
