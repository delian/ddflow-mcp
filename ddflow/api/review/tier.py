"""The reviewer-independence picker: which configured reviewer of the author's is most
independent, the tier a recorded review carries, and how far two model ids sit apart
(D-reviewer-independence-soft, DX-reviewer-independence-picker)."""

from __future__ import annotations

import re
from typing import Any

from ...services.gates import reviewers as GR
from ...services.leases.recovery import open_session_model
from ...services.review import retry as RT
from ...services.review.model import REVIEWED as RV_REVIEWED


def _author(st, cfg, agent: str) -> str:
    """The author identity a tier is judged against: the model the agent declared at
    `session start` (so the author's own model can be told from a sibling), else the
    configured `[agent].family` -- which also wins over a declared model of another
    family: a declaration outlives later sessions and may be old, the config is current.
    Nothing here is written to the log but the resulting tier."""
    declared, family = open_session_model(st, agent), cfg.agent.family
    if not declared or (
        family
        and GR.family_of_name_or_value(declared, cfg) != GR.family_of_name_or_value(family, cfg)
    ):
        return family
    return declared


def _tier_evidence(st, cfg, agent: str, best, results=None) -> dict[str, Any]:
    """`{"independence_tier": family|model|none}` for the review ``best`` against the
    author this agent declared (`[agent].family`, else its session model); empty when no
    author is known, because then nothing can be shown either way."""
    author = _author(st, cfg, agent)
    if not author:
        return {}
    # The gate's tier is the best among the reviews that reviewed, not `best`'s alone.
    reviewed = [r for r in ([best] if results is None else results) if r.status == RV_REVIEWED]
    if not reviewed:  # nothing reviewed: a review that could not run establishes nothing
        return {"independence_tier": "none"}
    rank = {"family": 0, "model": 1, "none": 2}
    # What several reviewers completed is as independent as its weakest piece.
    tiers = [
        max((GR.review_tier(cfg, author, m, f) for m, f in _served(r)), key=rank.__getitem__)
        for r in reviewed
    ]
    return {"independence_tier": min(tiers, key=rank.__getitem__)}


def _served(res) -> list[tuple[str, str]]:
    """(model, family) of every reviewer whose pieces count in ``res``."""
    return [(p["model"], p["family"]) for p in RT.suppliers(res)] or [(res.model, res.family)]


def _distance(author: str, model: str) -> int:
    """How far two model ids sit apart: the name parts only one of them has. A number
    (generation or size) counts double a word (the tier), so a different generation or
    size ranks farther than a different tier alone. Identical ids are 0."""

    def parts(ident: str) -> set[str]:
        return set(re.findall(r"[a-z]+|\d+(?:\.\d+)?", ident.lower()))

    return sum(2 if t[0].isdigit() else 1 for t in parts(author) ^ parts(model))


def prefer_independent(st, cfg, agent: str, revs: list) -> list:
    """``revs`` reordered so the most independent reviewer of the author comes first: a
    different family, then within one family the model FARTHEST from the author, and the
    author's own model last. The author's own model is never offered: it is left out, so
    when it is the only reviewer the gate is unavailable. Cross-family reviewers keep
    their declared `priority` order, because independence says nothing about which OTHER
    family is farther; it is only among the author's own family's models that the
    FARTHEST (a different generation or size, then a different tier) is the more
    independent one. No author known: unchanged."""
    author = _author(st, cfg, agent)
    if not author:
        return revs
    rank = {"family": 0, "model": 1, "none": 2}

    def key(r) -> tuple[int, int]:
        tier = GR.review_tier(cfg, author, r.model, r.resolved_family())
        # Farther only means "more independent" inside the author's family; across
        # families a declared priority (fastest first) still orders, as before.
        sub = -_distance(author, r.model) if tier == "model" else getattr(r, "priority", 100)
        return rank[tier], sub

    ordered = sorted(revs, key=key)
    # The author's own model never counts as a reviewer: it is left out; when it is the
    # only reviewer the gate is unavailable.
    return [r for r in ordered if not GR.is_author_model(r.model, author, cfg.agent.families)]
