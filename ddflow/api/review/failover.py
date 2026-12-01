"""Run a gate's reviewers, applying the ordered priority chain (DX-reviewer-failover)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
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
    evidence: dict[str, Any],
    *,
    rerun: bool = False,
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
    gate_order = RP.parse_gate_order(rc.gate_order)
    chain, rest = RP.order(revs, gate, default=list(rc.priority_default), gate_order=gate_order)
    if rerun:
        chain, rest = [], list(revs)
    elif gate in gate_order:
        # An explicit `gate_order` entry NAMES the reviewers for that gate: it does not
        # merely form a chain (bug B96f607edf1 runs the other reviewers and merges their
        # findings), so the un-named reviewers must not run. A rerun asks the reviewers that
        # ran the recorded chunks, exactly as recorded, so it keeps `rest` untouched.
        rest = []
        if not chain:
            requested = gate_order[gate]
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
    yield by_name.get(out.answer.reviewer, chain[0]), out.answer
