"""Evidence-backed obsolete-bug candidates for the periodic roadmap review.

Only an open bug tagged ``baseline-red`` whose EVERY named regression test passes on the
current base is a candidate. The recheck runner is injected: this module performs no I/O,
and a failed or unavailable recheck can never be mistaken for a pass. Candidates remain
PROPOSALS (``op=None``); the operator's approval and justified bug-closure route stay
outside this detector (D-roadmap-review-modes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .. import baseline_summary as BSUM
from . import classes as C

#: The finding kind this detector files (always a proposal, `classes.classify`).
KIND = "obsolete_baseline_red"
#: The tag the baseline-red filer puts on the bugs this detector reads (one definition).
TAG = BSUM.TAG


@dataclass(frozen=True)
class Recheck:
    """One runner-verified regression outcome; only ``passed`` supports obsolescence."""

    status: str
    commit: str = ""
    detail: str = ""


@dataclass
class Report:
    """Obsolete proposals and the rechecks that could not reach a verdict."""

    findings: list[C.Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: The fix task rechecked last (the caller's rotation point for the next pass), "" none.
    resume: str = ""


def _strings(value: Any) -> list[str]:
    """Non-empty strings from one scalar or a sequence, never characters or ``"None"``."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, Iterable):
        return []
    return [entry.strip() for entry in value if isinstance(entry, str) and entry.strip()]


def _tests(bug: Mapping[str, Any]) -> list[str]:
    return _strings(bug.get("regression_tests")) or _strings(bug.get("regression_test"))


def _proposal(
    bug_id: str, tests: list[str], outcomes: list[tuple[str, Recheck]], target: str = ""
) -> tuple[C.Finding | None, list[str]]:
    """One bug's proposal when its evidence supports it, plus every unavailable note."""
    unavailable = [pair for pair in outcomes if pair[1].status not in ("passed", "failed")]
    notes = [
        f"{bug_id}: recheck of {test} unavailable"
        + (f": {outcome.detail}" if outcome.detail else f" ({outcome.status})")
        for test, outcome in unavailable
    ]
    if unavailable or any(outcome.status != "passed" for _test, outcome in outcomes):
        return None, notes
    missing_commit = [
        test
        for test, outcome in outcomes
        if not isinstance(outcome.commit, str) or not outcome.commit.strip()
    ]
    if missing_commit:
        notes.append(
            f"{bug_id}: passing recheck has no checked commit for {', '.join(missing_commit)}"
        )
        return None, notes
    commits = {outcome.commit.strip() for _test, outcome in outcomes}
    if len(commits) != 1:
        notes.append(
            f"{bug_id}: passing rechecks name divergent commits {', '.join(sorted(commits))}"
        )
        return None, notes
    where = next(iter(commits))
    named = ", ".join(tests)
    # A proposal is filed on a live queue item: the bug's fix task when the caller names one
    # (the roadmap review's queue holds work items, not bugs), else the bug itself.
    also = f" and abandoning its fix task {target}" if target and target != bug_id else ""
    finding = C.Finding(
        KIND,
        C.classify(KIND),
        (target or bug_id,),
        f"{bug_id} no longer reproduces on {where}: propose closing it as obsolete{also}",
        f"{named} passed on {where}",
    )
    return finding, notes


def bug_of(finding: C.Finding) -> str:
    """The bug a finding straight from `baseline_red` proposes closing (its detail starts
    with the id, as `_proposal` writes it). Read it BEFORE findings are merged per fix task:
    a merged finding names several bugs."""
    return finding.detail.split(" ", 1)[0]


def _outcomes(
    bug_id: str, tests: list[str], recheck: Callable[[str, str], Recheck]
) -> list[tuple[str, Recheck]]:
    """One outcome per test; runner I/O failures become explicit unavailable results."""
    outcomes = []
    for test in tests:
        try:
            outcome = recheck(bug_id, test)
        except (OSError, TimeoutError) as exc:
            outcome = Recheck("unavailable", detail=f"{type(exc).__name__}: {exc}")
        outcomes.append((test, outcome))
    return outcomes


def baseline_red(
    bugs: Iterable[Mapping[str, Any]], recheck: Callable[[str, str], Recheck]
) -> Report:
    """Propose closing each baseline-red bug whose recorded red no longer reproduces.

    ``recheck(bug_id, test_id)`` runs the named test on the current base and returns its
    actual outcome and the commit checked. Every named test must pass on ONE named commit;
    all other outcomes leave the bug open. An unavailable or unrecognized outcome is explicit
    in ``notes`` so missing evidence is never silent.
    """
    report = Report()
    for bug in bugs:
        raw_id = bug.get("id")
        bug_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not bug_id:
            continue
        missing = [field for field in ("state", "tags") if field not in bug]
        if missing:
            report.notes.append(f"{bug_id}: cannot judge; missing {', '.join(missing)}")
            continue
        if bug.get("state") != "open" or TAG not in _strings(bug.get("tags")):
            continue
        if bug.get("regression_tests") is None and bug.get("regression_test") is None:
            report.notes.append(f"{bug_id}: cannot judge; no recorded regression fields")
            continue
        tests = _tests(bug)
        if not tests:
            continue
        outcomes = _outcomes(bug_id, tests, recheck)
        target = bug.get("target")
        finding, notes = _proposal(
            bug_id, tests, outcomes, target.strip() if isinstance(target, str) else ""
        )
        report.notes.extend(notes)
        if finding is not None:
            report.findings.append(finding)
    return report
