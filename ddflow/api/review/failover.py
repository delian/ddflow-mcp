"""Run a gate's reviewers, applying the ordered priority chain (DX-reviewer-failover)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...services import review as RV
from ...services import review_priority as RP

COOLDOWN_FILE = ("local", "reviewer-cooldown.json")


def run_reviewers(
    revs: list[Any],
    gate: str,
    cfg: Any,
    repo: Path,
    one: Callable[[Any], RV.ReviewResult],
    say: Callable[[str], None],
    *,
    rerun: bool = False,
) -> tuple[list[tuple[Any, RV.ReviewResult]], dict[str, Any]]:
    """(reviewer, result) pairs and the evidence to add. Reviewers outside the chain run as
    before; the chain contributes ONE pair, the reviewer that answered (or the last failure),
    and its attempts go to ``evidence["failover"]``. No chain = ``evidence`` empty. A
    ``rerun`` of recorded chunks asks the reviewer that ran them: it never fails over."""
    rc = cfg.review
    chain, rest = RP.order(
        revs, gate, default=list(rc.priority_default), gate_order=RP.parse_gate_order(rc.gate_order)
    )
    if rerun:
        chain, rest = [], list(revs)
    pairs = [(r, one(r)) for r in rest]
    if not chain:
        return pairs, {}
    out = RP.run_chain(
        chain,
        one,
        knobs=RP.Knobs(int(rc.failover_cooldown_s), int(rc.failover_retries)),
        store=RP.CoolDowns(repo.joinpath(".ddflow", *COOLDOWN_FILE)),
        say=say,
    )
    by_name = {r.name: r for r in chain}
    who = by_name.get(out.answer.reviewer, chain[0])
    return [*pairs, (who, out.answer)], {"failover": out.evidence}
