"""Run a gate's reviewers, applying the ordered priority chain (DX-reviewer-failover)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ...services import review as RV
from ...services import review_priority as RP
from ...services.review import retry as RT

COOLDOWN_FILE = ("local", "reviewer-cooldown.json")


def reviewer_order(
    revs: list[RV.Reviewer], gate: str, cfg: Any
) -> tuple[list[RV.Reviewer], list[RV.Reviewer], list[str] | None]:
    """The failover chain, reviewers run individually, and any explicitly requested names."""
    rc = cfg.review
    gate_order = RP.parse_gate_order(rc.gate_order)
    chain, rest = RP.order(revs, gate, default=list(rc.priority_default), gate_order=gate_order)
    requested = gate_order.get(gate)
    # A per-gate order names every reviewer the gate may run (B96f607edf1).
    return chain, [] if requested is not None else rest, requested


def run_reviewers(
    revs: list[Any],
    gate: str,
    cfg: Any,
    repo: Path,
    one: Callable[[Any], RV.ReviewResult],
    say: Callable[[str], None],
    evidence: dict[str, Any],
    *,
    rerun: bool = False,
    retry: Callable[[Any, list[str]], RV.ReviewResult] | None = None,
) -> Iterator[tuple[Any, RV.ReviewResult]]:
    """Yield (reviewer, result), one at a time, so a caller that refuses on one result stops
    the later reviewers from being run. A `gate_order` entry for the gate names its reviewers
    exactly: only those run, as one chain, and the gate's other reviewers are stopped. With no
    such entry, reviewers outside the chain (un-prioritised ones) run as before; the chain
    yields ONE pair, the reviewer that answered (or the last failure), and its attempts and
    members go to ``evidence["failover"]``. An explicit order with no eligible reviewer
    records its requested names and reason there without yielding a result. A ``rerun``
    of recorded chunks asks the reviewer that ran them and never fails over."""
    rc = cfg.review
    if rerun:
        chain, rest, requested = [], list(revs), None
    else:
        chain, rest, requested = reviewer_order(revs, gate, cfg)
    if requested is not None and not chain:
        evidence["failover"] = {
            "chain": [],
            "requested": requested,
            "reason": (
                f"[review].gate_order names no eligible reviewer for gate {gate!r}. "
                f"Requested {', '.join(requested)}. "
                "List a reviewer enabled for this gate or remove the gate's explicit order."
            ),
        }
    for r in rest:
        yield r, one(r)
    if not chain:
        return
    out = RP.run_chain(
        chain,
        one,
        knobs=RP.Knobs(int(rc.failover_cooldown_s), int(rc.failover_retries)),
        store=RP.CoolDowns(repo.joinpath(".ddflow", *COOLDOWN_FILE)),
        say=say,
    )
    evidence["failover"] = {**out.evidence, "chain": [r.name for r in chain]}
    by_name = {r.name: r for r in chain}
    answer = out.answer
    if retry is not None and rc.retry_unreviewed and answer.status == RV.PARTIAL:
        tried = {a.get("reviewer") for a in out.evidence.get("attempts", ())}
        tried.add(answer.reviewer)
        files = RT.lost_files(answer)
        nxt = next((r for r in chain if r.name not in tried), None)
        if nxt is not None and files:
            say(f"→ retrying {len(answer.unreviewed)} unreviewed chunk(s) on {nxt.name}")
            RT.fold(answer, retry(nxt, files))
    yield by_name.get(answer.reviewer, chain[0]), answer
