"""Where a review gate's findings stand, for the round-cap skip rule and the filing that
follows every automatic skip (D-skip-at-round-cap-default).

One classification, read from the records ddflow keeps -- the gate's recorded rounds, the
triage verdicts and the live queue -- never from what an agent says:

- ``untriaged``: a finding of the LATEST round with no verdict;
- ``refuted``: shown false;
- ``fixed``: confirmed and answered by the code -- a later delta round or a complete clean
  full round did not raise it again (`failed_review._cleared_after_delta`), or its triage
  probe says `fixed in <sha>` and names a test node, and the item's
  `[approvals].policy_test_gate` (default `unit_tests`) passed on record at a head that
  contains that commit;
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
from .failed_review import _cleared_after_delta, _filed, _filing_ids, _findings_payload
from .rounds import rounds_used
from .stale_head import tested_head

UNTRIAGED, REFUTED, FIXED, FILED, OPEN = "untriaged", "refuted", "fixed", "filed", "open"
#: The explicit form a fix commit is named in, as `filed as <id>` names a filing: a bare hex
#: word in prose ("a regression of deadbee1") is no claim that it fixed anything.
_FIXED_IN = re.compile(r"\bfixed\s+(?:in|by)\s+([0-9a-f]{7,40})\b", re.IGNORECASE)
_TEST = re.compile(r"[\w./-]+\.py::[\w\[\]:.-]+")

Ancestor = Callable[[Any, str, str], "bool | None"]


@dataclass(frozen=True)
class ReviewFinding:
    digest: str
    title: str
    severity: str
    location: str
    verdict: str
    state: str

    def severe(self, cfg: Config) -> bool:
        """Is this a severity the rule never leaves unfixed (`policy_unfixed_severities`)?"""
        return self.severity in {s.strip().lower() for s in cfg.approvals.policy_unfixed_severities}


def fixed_by_commit(it, probe: str, cfg: Config, ancestor: Ancestor | None = None) -> bool:
    """Does ``probe`` say `fixed in <sha>` (or `fixed by <sha>`) and name a test node, with the
    item's `policy_test_gate` passed on record AT a head that contains that commit? The pass
    must have run the fix: a pass recorded before it, or one that names no tested head, proves
    nothing. Fails closed: no project root, no test named, no such form, or git unable to tell
    is no fix."""
    test_gate = cfg.approvals.policy_test_gate
    if not probe or cfg.root is None or it.gate_outcome(test_gate) != "passed":
        return False
    rec = it.gates.get(test_gate)
    head = tested_head(rec.evidence) if rec is not None and rec.evidence else ""
    if not head or not _TEST.search(probe):
        return False
    check = ancestor or GIT.is_ancestor
    return any(check(cfg.root, sha, head) is True for sha in _FIXED_IN.findall(probe))


def _latest_findings(it, gate: str) -> list[dict] | None:
    """The numbered findings of ``gate``'s latest REVIEW round (a hand record carries none of
    its own), [] when no review numbered any, or None when they cannot be read back."""
    for run in reversed(it.runs_of(gate)):
        ev = LB.full(run.evidence or {})
        if "review_kind" in ev or "chunk_findings" in ev:
            return _findings_payload(ev)
    return []


def _state_of(it, cfg, runs, digest, tri, latest, known, ancestor) -> str:
    """One finding's state (module docstring); "" for an untriaged finding of an earlier
    round that the latest round no longer carries."""
    verdict = tri.get("verdict", "")
    probe = str(tri.get("probe") or "")
    if verdict == "refuted":
        return REFUTED
    if verdict == "confirmed":
        if _cleared_after_delta(runs, digest) or fixed_by_commit(it, probe, cfg, ancestor):
            return FIXED
        return FILED if _filed(probe, known) else OPEN
    return UNTRIAGED if latest else ""


def _text(f: Mapping, tri: Mapping, key: str) -> str:
    return str(f.get(key) or tri.get(key) or "")


def classify_findings(
    st, cfg: Config, it, gate: str, *, ancestor: Ancestor | None = None
) -> list[ReviewFinding] | None:
    """Every finding of ``gate`` that bears on a skip, classified; None when the recorded
    findings cannot be read back (nothing may then be assumed settled)."""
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
        for f in _findings_payload(run.evidence or {}) or []:
            seen.setdefault(f["digest"], f)
    for f in latest:
        seen.setdefault(f["digest"], f)
    now = {f["digest"] for f in latest}
    known = _filing_ids(st)
    out: list[ReviewFinding] = []
    for digest, f in seen.items():
        tri = mine.get(digest, {})
        verdict = tri.get("verdict", "")
        state = _state_of(it, cfg, runs, digest, tri, digest in now, known, ancestor)
        if not state:
            continue  # an earlier round's finding the latest round re-reviewed away
        out.append(
            ReviewFinding(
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
    if _latest_findings(it, gate) == []:
        return f"{gate} failed with no numbered findings on record"
    rows = classify_findings(st, cfg, it, gate, ancestor=ancestor)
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
