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
triaged stays ``untriaged`` unless a later round cleared it (`_cleared_after_delta`); an
earlier round's findings that cannot be read back make the whole answer unreadable."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ...adapters import git as GIT
from ...config import Config
from .. import logblobs as LB
from .failed_review import _cleared_after_delta, _filed, _filing_ids, _findings_payload
from .rounds import rounds_used
from .stale_head import tested_head
from .unanswered import why_unanswered

UNTRIAGED, REFUTED, FIXED, FILED, OPEN = "untriaged", "refuted", "fixed", "filed", "open"
#: The explicit form a fix commit is named in, as `filed as <id>` names a filing: a clause
#: (the probe's start, or after `;`, `.`, `:` or a line break) that OPENS with `fixed in|by
#: <sha>`. A bare hex word in prose ("a regression of deadbee1") is no claim, and neither is
#: any word before `fixed` ("not yet fully fixed in", "partly fixed by"): no negation list to
#: outguess, the claim is affirmative by its position alone.
_FIXED_IN = re.compile(r"(?:^|[;.:\n])\s*fixed\s+(?:in|by)\s+([0-9a-f]{7,40})\b", re.IGNORECASE)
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


def _defines(source: str, parts: list[str]) -> bool:
    """Does ``source`` define the test node ``parts`` (`[Class, ...,] test_name`) as pytest
    would collect it: a module-level (async) `test*` function, or one inside the named
    `Test*` classes? A comment, a string, a nested helper or another class's method is not."""
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError):
        return False
    *classes, name = parts
    for cls in classes:
        bound = _bound(body, cls)
        if not isinstance(bound, ast.ClassDef) or not cls.startswith("Test"):
            return False
        body = bound.body
    return name.startswith("test") and isinstance(
        _bound(body, name), (ast.FunctionDef, ast.AsyncFunctionDef)
    )


def _bound(body: list[ast.stmt], name: str) -> ast.stmt | None:
    """The statement that binds ``name`` LAST in ``body``, as Python resolves it: a later
    `class`, `def` or assignment of the same name shadows an earlier definition."""
    last = None
    for n in body:
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {n.name}
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            names = {t.id for t in targets if isinstance(t, ast.Name)}
        else:
            continue
        if name in names:
            last = n
    return last


def _test_at(root, head: str, node: str) -> bool:
    """Is test ``node`` (`path.py::[Class::]name[params]`) defined in ``head``'s tree?"""
    path, _, rest = node.partition("::")
    parts = rest.split("[", 1)[0].split("::")
    shown = GIT.run(root, "show", f"{head}:{path}")
    return bool(parts[-1]) and shown.ok and _defines(shown.out, parts)


def _fix_shas(probe: str) -> list[str]:
    """The shas ``probe`` names as the fix: each clause that opens with `fixed in|by <sha>`."""
    return _FIXED_IN.findall(probe)


def fixed_by_commit(it, probe: str, cfg: Config, ancestor: Ancestor | None = None) -> bool:
    """Does ``probe`` say `fixed in <sha>` (or `fixed by <sha>`) and name a test node, with the
    item's `policy_test_gate` passed on record AT a head that contains that commit, the commit
    new on the item (not already on its base), and the named test defined at that head? A
    pass recorded before the fix, one that names no tested head, a commit the base already had
    or a test that does not exist proves nothing. Fails closed: no project root, no base, no
    such form, or git unable to tell is no fix."""
    test_gate = cfg.approvals.policy_test_gate
    base = it.base_sha or it.base
    if not probe or cfg.root is None or not base or it.gate_outcome(test_gate) != "passed":
        return False
    rec = it.gates.get(test_gate)
    head = tested_head(rec.evidence) if rec is not None and rec.evidence else ""
    tests = _TEST.findall(probe)
    if not head or not tests or not all(_test_at(cfg.root, head, t) for t in tests):
        return False
    check = ancestor or GIT.is_ancestor
    return any(
        check(cfg.root, sha, head) is True and check(cfg.root, sha, base) is False
        for sha in _fix_shas(probe)
    )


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
    round that a later round cleared (`_cleared_after_delta`): an earlier round's untriaged
    finding no later round re-checked is still untriaged."""
    verdict = tri.get("verdict", "")
    probe = str(tri.get("probe") or "")
    if verdict == "refuted":
        return REFUTED
    if verdict == "confirmed":
        if _cleared_after_delta(runs, digest) or fixed_by_commit(it, probe, cfg, ancestor):
            return FIXED
        return FILED if _filed(probe, known) else OPEN
    return UNTRIAGED if latest or not _cleared_after_delta(runs, digest) else ""


def _text(f: Mapping, tri: Mapping, key: str) -> str:
    return str(f.get(key) or tri.get(key) or "")


#: Severity order, mildest first; an unknown label ranks below every known one.
_RANK = ("low", "medium", "high", "critical")


def _worst(*labels: object) -> str:
    """The most severe of ``labels`` (lower-cased): one finding raised MEDIUM in one round
    and HIGH in a later one is HIGH -- an earlier, milder record never masks escalation."""
    named = [str(x or "").strip().lower() for x in labels]
    return max(named, key=lambda s: _RANK.index(s) if s in _RANK else -1, default="")


def _is_round(run) -> bool:
    ev = LB.full(run.evidence or {})
    return "review_kind" in ev or "chunk_findings" in ev


def _latest_round_problem(it, gate: str) -> str:
    """Why the failure on record is not one the numbered rounds answer: the newest record is
    a hand-recorded failure no review numbered, or no round numbered any finding."""
    runs = it.runs_of(gate)
    if runs and not _is_round(runs[-1]):
        return f"the latest {gate} failure is a hand record, not a review round"
    if other := why_unanswered(it, gate):  # an older one, under a newer round
        return other
    if _latest_findings(it, gate) == []:
        return f"{gate} failed with no numbered findings on record"
    return ""


def _live_filing_ids(st) -> frozenset[str]:
    """`failed_review._filing_ids` narrowed to LIVE work: a finished task or a closed bug
    tracks nothing any more, so a finding `filed as` one is not filed."""
    return frozenset(
        i
        for i in _filing_ids(st)
        if (i in st.items and not st.items[i].terminal) or (i in st.bugs and st.bugs[i].open)
    )


def _round_findings(run) -> list[dict] | None:
    """One recorded run's findings: [] for a run that carries none of its own (a hand record,
    an outage, a pass), None for a FAILED review round whose findings are null, absent or
    malformed -- what it found is hidden, so nothing of it may be assumed settled."""
    ev = LB.full(run.evidence or {})
    is_review = "review_kind" in ev or "chunk_findings" in ev
    found = _findings_payload(ev) if is_review else []
    if found is None and run.outcome != "failed" and ev.get("chunk_findings") is None:
        return []
    return found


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
    worst: dict[str, str] = {}
    for run in runs:
        found = _round_findings(run)
        if found is None:
            return None  # findings that cannot be read back: nothing may be assumed settled
        for f in found:
            seen.setdefault(f["digest"], f)
            worst[f["digest"]] = _worst(worst.get(f["digest"]), f.get("severity"))
    for f in latest:
        seen.setdefault(f["digest"], f)
        worst[f["digest"]] = _worst(worst.get(f["digest"]), f.get("severity"))
    now = {f["digest"] for f in latest}
    known = _live_filing_ids(st)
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
                severity=_worst(worst.get(digest), f.get("severity"), tri.get("severity")),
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
    if why := _latest_round_problem(it, gate):
        return why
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
