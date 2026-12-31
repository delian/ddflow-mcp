"""Ordered reviewer priority and failover (DX-reviewer-failover).

Reviewers that a NAME LIST places in the failover order -- a name in
`[review].priority_default`, or a per-gate order in `[review].gate_order` -- form a CHAIN:
they are tried in order and the first that ANSWERS is the review. A reviewer that is
unavailable (transport error, HTTP 401/403/429/5xx, quota, a key reported as leaked, a
missing key, a timeout) is put on a cool-down and the next one is tried; once every
reviewer of the chain has failed the chain is tried again after the cool-down. A reviewer
that answered REVIEWED -- findings or not -- is never failed over. A reviewer's `priority`
FIELD does not place it in the chain -- that field only orders the gate's pool WITHIN its
cross-family tier (`_order_cross_family_first`). A reviewer no name list places runs as
before (all of them). A `gate_order` entry for a gate names it exactly: only those named
reviewers run for that gate (the caller drops the rest). One engine: a lane's model
fallback calls `run_chain` with its own `call`.

Pure apart from the cool-down file, which lives in the machine-local layer."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import clock as _clock
from ..infra.fsio import atomic_write
from .review import UNAVAILABLE, Reviewer, ReviewResult

#: Reasons that are the caller's, not the reviewer's: another reviewer cannot help.
NOT_THE_REVIEWERS = ("the diff is empty",)


@dataclass(frozen=True)
class Knobs:
    """`[review].failover_cooldown_s` / `failover_retries`."""

    cooldown_s: int = 300
    max_retries: int = 1


@dataclass
class Outcome:
    """``answer`` is the result of the reviewer that answered (or the last failure);
    ``evidence`` records every reviewer tried, each skip's reason, the retries and who
    answered."""

    answer: ReviewResult
    results: list[ReviewResult]
    evidence: dict[str, Any] = field(default_factory=dict)


def parse_gate_order(entries: list[str] | None) -> dict[str, list[str]]:
    """``["critic=kimi,gemini"]`` -> ``{"critic": ["kimi", "gemini"]}``; malformed entries are skipped."""
    out: dict[str, list[str]] = {}
    for e in entries or []:
        gate, sep, names = str(e).partition("=")
        listed = [n.strip() for n in names.split(",") if n.strip()]
        if sep and gate.strip() and listed:
            out[gate.strip()] = listed
    return out


def order(
    revs: list[Reviewer], gate: str, *, default: list[str], gate_order: dict[str, list[str]]
) -> tuple[list[Reviewer], list[Reviewer]]:
    """(chain in try order, the rest). The gate's own list wins; else the project default
    (`[review].priority_default`), a reviewer-NAME list in try order. A reviewer joins the
    chain only when a name list names it; a reviewer's `priority` field never enters the
    chain -- it only orders the gate's pool within its cross-family tier
    (`_order_cross_family_first`)."""
    explicit = gate_order.get(gate)
    if explicit:
        chain = [r for n in explicit for r in revs if r.name == n]
    else:
        pos = {n: i for i, n in enumerate(default)}
        mine = [r for r in revs if r.name in pos]
        chain = sorted(mine, key=lambda r: pos[r.name])
    names = {r.name for r in chain}
    return chain, [r for r in revs if r.name not in names]


class CoolDowns:
    """Reviewer name -> epoch seconds until which it is skipped; a file, so a later gate run
    skips a reviewer a former run found down. Unreadable or unwritable = no memory, no error."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, float]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(k): float(v) for k, v in data.items()}
        except (OSError, ValueError, TypeError, OverflowError, AttributeError):
            return {}

    def _save(self, data: dict[str, float]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.path, json.dumps(data))
        except OSError:
            pass

    def left(self, name: str, now: float) -> float:
        return max(0.0, self._load().get(name, 0.0) - now)

    def mark(self, name: str, until: float) -> None:
        data = self._load()
        data[name] = until
        self._save(data)

    def clear(self, name: str) -> None:
        data = self._load()
        if data.pop(name, None) is not None:
            self._save(data)


def run_chain(
    chain: list[Reviewer],
    call: Callable[[Reviewer], ReviewResult],
    *,
    knobs: Knobs,
    store: CoolDowns,
    now: Callable[[], float] = _clock.DEFAULT.wall,
    sleep: Callable[[float], None] = _clock.DEFAULT.sleep,
    say: Callable[[str], None] = lambda s: None,
) -> Outcome:
    attempts: list[dict[str, Any]] = []
    results: list[ReviewResult] = []
    last: ReviewResult | None = None
    if not chain:
        return Outcome(
            ReviewResult(
                reviewer="",
                model="",
                family="",
                reason="no reviewer of the gate is in the chain",
            ),
            results,
            {"attempts": [{"reviewer": "", "reason": "the chain is empty"}], "answered_by": ""},
        )
    for rnd in range(knobs.max_retries + 1):
        if rnd:
            say(f"→ every reviewer of the chain failed; retrying in {knobs.cooldown_s}s")
            attempts.append({"retry": rnd, "after_s": knobs.cooldown_s})
            sleep(knobs.cooldown_s)
        for rev in chain:
            wait = store.left(rev.name, now())
            if wait > 0:
                attempts.append({"reviewer": rev.name, "skipped": f"cooling down {wait:.0f}s more"})
                continue
            res = call(rev)
            results.append(res)
            last = res
            if res.status != UNAVAILABLE:
                store.clear(rev.name)
                attempts.append({"reviewer": rev.name, "status": res.label, "family": res.family})
                return Outcome(res, results, _evidence(attempts, res))
            if res.reason.startswith(NOT_THE_REVIEWERS):
                # The caller's reason, not the reviewer's: no other reviewer can help, so
                # stop here WITHOUT recording an answerer (an empty diff reviewed nobody).
                attempts.append({"reviewer": rev.name, "status": res.label})
                return Outcome(res, results, _evidence(attempts, None))
            store.mark(rev.name, now() + knobs.cooldown_s)
            row = {"reviewer": rev.name, "status": res.label, "reason": res.reason[:300]}
            attempts.append({**row, "findings": len(res.findings)} if res.findings else row)
            say(f"→ {rev.name} unavailable ({res.reason[:120]}); trying the next reviewer")
    if last is None:
        first = chain[0]
        last = ReviewResult(
            reviewer=first.name,
            model=first.model,
            family=first.resolved_family(),
            reason="every reviewer of the chain is cooling down",
        )
    return Outcome(last, results, _evidence(attempts, None))


def keep_findings(answer: ReviewResult, results: list[ReviewResult]) -> None:
    """Add to ``answer`` what the other ``results`` of its chain found before they failed, each claim
    once and in the name of the reviewer that made it: the next reviewer's silence refutes nothing
    (B-review-findings-lost-on-failover)."""
    have = {f.digest for f in answer.findings}
    for res in results:
        for f in res.findings if res is not answer else ():
            if f.digest not in have:
                have.add(f.digest)
                answer.findings.append(f)


def _evidence(attempts: list[dict[str, Any]], answer: ReviewResult | None) -> dict[str, Any]:
    ev: dict[str, Any] = {"attempts": attempts, "answered_by": answer.reviewer if answer else ""}
    if answer:
        ev["answered_family"] = answer.family
    return ev
