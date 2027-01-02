"""rubber_duck and critic of one item by two different models, when that can be had
(D-two-models-preferred, B-one-model-reviews-both-gates).

The gate that runs second asks a reviewer with another model first; the model of the first gate stays
as the last resort. Nobody is asked who would not be asked without this: a reviewer that is disabled,
does not serve the gate, is cooling down, or is left out of the gate's explicit order
(`[review].gate_order`) may be left out because it costs money, so it is named and not called. For
high-risk files (`[review].risk_globs`) one model for both gates is warned of; nothing is blocked."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ...services import review as RV
from ...services import reviewer_trust as RT
from ...services import two_models as TM
from ...services.gates import reviewers as GR
from .failover import reviewer_order
from .tier import _served


@dataclass
class Second:
    """What the other gate's review asks of this one; empty (``other`` = "") when there is none."""

    cfg: Any
    gate: str
    author: str = ""
    other: str = ""
    models: list[str] = field(default_factory=list)  #: who did the other gate
    risky: list[str] = field(default_factory=list)
    pool: list[Any] = field(default_factory=list)  #: the gate's reviewers that could be asked

    def _same(self, model: str) -> bool:
        return any(TM.same_model(model, m, self.cfg.agent.families) for m in self.models)

    def _rank(self, r) -> tuple[bool, bool]:
        """Independence of the author comes before a second model."""
        tier = GR.review_tier(self.cfg, self.author, r.model, r.resolved_family())
        return (bool(self.author) and tier == "none", self._same(r.model))

    def prefer(self, revs: list[Any]) -> list[Any]:
        """``revs`` with those of another model first, each part in its own order."""
        return sorted(revs, key=self._rank) if self.models else list(revs)

    def _why(self, results, evidence: dict[str, Any]) -> str:
        """Why no other model did this gate: what became of each reviewer that has one."""
        tried = {r.reviewer: r.reason or r.status for r in results if r.status != RV.REVIEWED}
        for a in (evidence.get("failover") or {}).get("attempts", ()):
            if name := a.get("reviewer"):
                tried[name] = str(a.get("reason") or a.get("skipped") or "no answer")
        others = [r for r in self.pool if not self._same(r.model)]
        chain, rest, _asked = reviewer_order(self.pool, self.gate, self.cfg)
        able = {r.name for r in (*chain, *rest)}
        said = [
            f"{r.name}: {' '.join(tried.get(r.name, 'not asked').split())[:120]}"
            for r in others
            if r.name in able
        ]
        if out := [r.name for r in others if r.name not in able]:
            said.append(f"not in [review].gate_order for {self.gate}: {', '.join(out)}")
        return "; ".join(said) or f"no reviewer of {self.gate} has another model"

    def evidence(self, results, evidence: dict[str, Any]) -> dict[str, Any]:
        """``two_models`` for the gate record; {} when there is no other review, or this one failed to
        review."""
        mine = [m for r in results if r.status == RV.REVIEWED for m, _family in _served(r)]
        if not self.models or not mine:
            return {}
        met = any(not self._same(m) for m in mine)
        return {
            "two_models": {
                "other_gate": self.other,
                "met": met,
                "why": "" if met else self._why(results, evidence),
                "risky": self.risky[: TM.RISKY_SHOWN],
            }
        }

    def warning(self, results, evidence: dict[str, Any]) -> str:
        """What is said of high-risk files that one model reviewed for both gates, "" otherwise."""
        got = self.evidence(results, evidence).get("two_models")
        if not got or got["met"] or not self.risky:
            return ""
        return (
            f"WARNING: one model did both {self.other} and {self.gate}, and "
            f"{TM.name_risky(self.risky)} is high-risk ([review].risk_globs). {got['why']}. Nothing is "
            f"blocked; `ddflow review <item> --gate {self.gate}` asks for another model again"
        )

    def note(self, results, evidence: dict[str, Any], say: Callable[[str], None]) -> None:
        """Put the rule's outcome into ``evidence`` of this round, and say the warning."""
        warned = self.warning(results, evidence)
        evidence.update(self.evidence(results, evidence))
        if warned:
            say(warned)


def second_for(
    cfg,
    it,
    gate: str,
    author: str,
    pool: list[Any],
    every: list[Any],
    risky: Callable[[], list[str]],
) -> Second:
    """What ``gate`` of ``it`` is to differ from. ``pool``: the gate's reviewers; ``every`` configured
    one, since who did the other gate may not serve this one; ``risky``: reads the high-risk files of the item's whole diff, asked only when there is a review to differ from."""
    other = TM.other_gate(gate)
    rec = it.gates.get(other) if it is not None and other else None
    models = [_named(m, rec, every) for m in TM.models_that_reviewed(rec)]
    if not models:
        return Second(cfg, gate)
    return Second(cfg, gate, author, other, models, risky(), list(pool))


def _named(model: str, rec, every: list[Any]) -> str:
    """``model``, or, when the log redacts it, that of the configured reviewer the record names."""
    if not TM.is_redacted(model):
        return model
    who = RT.who_recorded(rec.evidence or {}, every)
    return who.model if who is not None else model
