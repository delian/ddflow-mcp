"""Where a review gate's findings stand, for the round-cap skip rule and the filing that
follows every automatic skip (D-skip-at-round-cap-default).

One classification, read from the records ddflow keeps -- the gate's recorded rounds, the
triage verdicts and the live queue -- never from what an agent says:

- ``untriaged``: a finding of the LATEST round with no verdict;
- ``refuted``: shown false;
- ``fixed``: confirmed and answered by the code -- a later delta round or a complete clean
  full round did not raise it again (`failed_review._cleared_after_delta`), or its triage
  probe names a commit on the item's branch AND a test node, and the item's
  `[approvals].policy_test_gate` (default `unit_tests`) passed on record;
- ``filed``: confirmed and tracked as live work (the probe names a bug or task that exists,
  `failed_review._filed`);
- ``open``: confirmed and none of the above -- the quality debt a skip leaves.

A finding an earlier round raised that the latest round no longer carries and nobody
triaged is not listed: the later round re-reviewed that code."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ...adapters import git as GIT
from ...config import Config
from ...core import blobref as B
from .. import logblobs as LB
from . import failed_review as FR
from .rounds import rounds_used

UNTRIAGED, REFUTED, FIXED, FILED, OPEN = "untriaged", "refuted", "fixed", "filed", "open"
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_TEST = re.compile(r"[\w./-]+\.py::[\w\[\]:.-]+")

Ancestor = Callable[[Any, str, str], "bool | None"]


@dataclass(frozen=True)
class Finding:
    digest: str
    title: str
    severity: str
    location: str
    verdict: str
    state: str

    def severe(self, cfg: Config) -> bool:
        """Is this a severity the rule never leaves unfixed (`policy_unfixed_severities`)?"""
        return self.severity in {s.strip().lower() for s in cfg.approvals.policy_unfixed_severities}


def _branch(it) -> str:
    return it.branch or (it.lease.branch if it.lease is not None else "")


def fixed_by_commit(it, probe: str, cfg: Config, ancestor: Ancestor | None = None) -> bool:
    """Does ``probe`` name a fix commit ddflow can find on ``it``'s branch, plus a test node,
    with the item's `policy_test_gate` passed on record? Fails closed: no project root, no
    branch, no test named or git unable to tell is no fix."""
    if not probe or cfg.root is None or it.gate_outcome(cfg.approvals.policy_test_gate) != "passed":
        return False
    branch = _branch(it)
    if not branch or not _TEST.search(probe):
        return False
    check = ancestor or GIT.is_ancestor
    return any(check(cfg.root, sha, branch) is True for sha in _SHA.findall(probe))


def _latest_findings(it, gate: str) -> list[dict] | None:
    """The numbered findings of ``gate``'s latest review, or None when they cannot be read."""
    from .outcomes import _review_evidence, is_triageable  # lazy: outcomes imports us back

    found = _review_evidence(it, gate).get("chunk_findings")
    if isinstance(found, B.Unavailable):
        return None
    if found in (None, []):
        return []
    return list(found) if is_triageable(found) else None


def _state_of(it, cfg, runs, digest, tri, latest, known, ancestor) -> str:
    """One finding's state (module docstring); "" for an untriaged finding of an earlier
    round that the latest round no longer carries."""
    verdict = tri.get("verdict", "")
    probe = str(tri.get("probe") or "")
    if verdict == "refuted":
        return REFUTED
    if verdict == "confirmed":
        if FR._cleared_after_delta(runs, digest) or fixed_by_commit(it, probe, cfg, ancestor):
            return FIXED
        return FILED if FR._filed(probe, known) else OPEN
    return UNTRIAGED if latest else ""


def _text(f: Mapping, tri: Mapping, key: str) -> str:
    return str(f.get(key) or tri.get(key) or "")


def findings(
    st, cfg: Config, it, gate: str, *, ancestor: Ancestor | None = None
) -> list[Finding] | None:
    """Every finding of ``gate`` that bears on a skip, classified; None when the recorded
    findings cannot be read back (nothing may then be assumed settled)."""
    from .outcomes import is_triageable  # lazy: outcomes imports us back

    latest = _latest_findings(it, gate)
    if latest is None:
        return None
    mine: Mapping[str, dict] = it.triage.get(gate, {})
    runs = it.runs_of(gate)
    seen: dict[str, dict] = {}
    for run in runs:
        found = LB.full(run.evidence or {}).get("chunk_findings")
        if isinstance(found, B.Unavailable):
            return None
        for f in found if is_triageable(found) else []:
            seen.setdefault(f["digest"], f)
    for f in latest:
        seen.setdefault(f["digest"], f)
    now = {f["digest"] for f in latest}
    known = FR._filing_ids(st)
    out: list[Finding] = []
    for digest, f in seen.items():
        tri = mine.get(digest, {})
        verdict = tri.get("verdict", "")
        state = _state_of(it, cfg, runs, digest, tri, digest in now, known, ancestor)
        if not state:
            continue  # an earlier round's finding the latest round re-reviewed away
        out.append(
            Finding(
                digest=digest,
                title=_text(f, tri, "title") or _text(f, tri, "location") or "a finding",
                severity=_text(f, tri, "severity").strip().lower(),
                location=_text(f, tri, "location"),
                verdict=verdict,
                state=state,
            )
        )
    return out


def exhausted_rounds_problem(
    st,
    cfg: Config,
    it,
    gate: str,
    args: Mapping[str, Any],
    reason: str,
    *,
    ancestor: Ancestor | None = None,
) -> str:
    """Why the standing rule `skip_exhausted_rounds_triaged` may NOT answer this skip of
    ``gate`` on ``it``, or "" when ddflow verified every condition."""
    if args:
        return "the rule answers a plain skip only, never a hand-recorded outcome"
    if not (reason or "").strip():
        return "the skip gives no reason"
    if it.gate_outcome(gate) != "failed":
        return f"{gate} is not a failed review"
    cap, used = cfg.review.max_rounds, rounds_used(it, gate)
    if cap <= 0 or used != cap:
        return f"{used} review rounds used, the cap [review].max_rounds is {cap}"
    from .outcomes import triage_counts  # lazy: outcomes imports us back

    if triage_counts(it, gate) is None:
        return f"{gate} failed with no numbered findings on record"
    rows = findings(st, cfg, it, gate, ancestor=ancestor)
    if rows is None:
        return "the recorded findings cannot be read back"
    if left := [f for f in rows if f.state == UNTRIAGED]:
        return f"{len(left)} finding(s) untriaged"
    if left := [f for f in rows if f.state == OPEN]:
        return f"{len(left)} confirmed finding(s) neither fixed nor filed"
    if left := [f for f in rows if f.severe(cfg) and f.verdict == "confirmed" and f.state != FIXED]:
        severities = "/".join(cfg.approvals.policy_unfixed_severities)
        return f"{len(left)} confirmed {severities} finding(s) not fixed (filing is not enough)"
    return ""
