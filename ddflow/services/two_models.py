"""Which models did rubber_duck and critic of an item, and what is said of it (D-two-models-preferred:
two are preferred; for high-risk files one is warned of, and nothing is blocked). The review that asks
for the second one is `api/review/second.py`."""

from __future__ import annotations

from typing import Any

from ..config import family_for
from ..config_sections.agent import AgentConfig
from ..core.digest import MARKER
from ..core.globs import match
from ..core.weights import same_weights
from .gates.review_author import _pieces_of

#: The two gates that two different models do when that can be had (D-two-models-preferred).
TWO_MODELS = ("rubber_duck", "critic")
#: Most high-risk files a record or a line names.
RISKY_SHOWN = 3


def other_gate(gate: str) -> str:
    """The gate ``gate`` shares the rule with, "" for a gate outside it."""
    return next((g for g in TWO_MODELS if g != gate), "") if gate in TWO_MODELS else ""


def is_redacted(model: str) -> bool:
    """Whether the log holds a redaction mark in place of the model's name."""
    return bool(MARKER.fullmatch(model))


def same_model(one: str, other: str, families: dict[str, str]) -> bool:
    """Whether the two ids name one model, however each is spelled."""
    return same_weights(one, other, is_model=lambda ident: bool(family_for(ident, families)))


def models_that_reviewed(rec: Any) -> list[str]:
    """The models behind a gate record: of each piece when several shared the review. [] when no
    review ran."""
    if rec is None or rec.outcome not in ("passed", "failed", "partial"):
        return []
    ev = rec.evidence or {}
    name = str(ev.get("reviewer") or "")
    said = [str(p.get("model") or "") for p in _pieces_of(ev, name)] or [str(ev.get("model") or "")]
    return [m for m in dict.fromkeys(said) if m] if name else []


def name_risky(files: list[str]) -> str:
    more = f" and {len(files) - RISKY_SHOWN} more" if len(files) > RISKY_SHOWN else ""
    return ", ".join(files[:RISKY_SHOWN]) + more


def _pair(it: Any) -> tuple[list[list[str]], dict[str, Any], bool | None]:
    """(the models of each gate, what the latest review that judged the rule recorded of it, whether
    one model did both). None: it cannot be told, since the log redacts a name and no record says it."""
    recs = [it.gates.get(g) for g in TWO_MODELS]
    models = [models_that_reviewed(r) for r in recs]
    if not all(models):
        return models, {}, None
    judged = [(str(r.at or ""), (r.evidence or {}).get("two_models") or {}) for r in recs]
    judged = [row for row in judged if "met" in row[1]]
    if judged:
        said = max(judged, key=lambda row: row[0])[1]
        return models, said, not said["met"]
    every = {m for ms in models for m in ms}
    if _combined(it):
        return models, {}, True
    if any(map(is_redacted, every)):
        return models, {}, None
    first = models[0][0]
    return models, {}, all(same_model(first, m, AgentConfig().families) for m in every)


def _combined(it: Any) -> bool:
    ids = {(it.gates[g].evidence or {}).get("review_id") for g in TWO_MODELS}
    return len(ids) == 1 and ids != {None}


def two_model_notes(it: Any) -> list[str]:
    """The line of `gate status` that names the models of the two gates, once both reviewed."""
    models, said, one = _pair(it)
    if not all(models):
        return []
    if not one:
        by = ", ".join(f"{g} by {' + '.join(m)}" for g, m in zip(TWO_MODELS, models, strict=True))
        unsure = " (a name is redacted: whether they are two cannot be told)" if one is None else ""
        return [f"models: {by}{unsure}"]
    line = f"one model did both {' and '.join(TWO_MODELS)}: {models[0][0]}"
    if _combined(it):
        return [f"{line} (one combined review of a small change)"]
    line += f" ({said['why']})" if said.get("why") else ""
    risky = said.get("risky")
    return [line + (f"; high-risk: {name_risky(risky)}" if risky else "")]


def one_model_on_risk(it: Any, paths: list[str] | None, globs: list[str]) -> list[str]:
    """What the closing report says when one model did both gates of an item whose FINAL files
    ``paths`` hold a high-risk one (``globs``: `[review].risk_globs`)."""
    models, said, one = _pair(it)
    risky = [p for p in paths or () if any(match(p, g, bare_any_depth=True) for g in globs)]
    if not all(models) or one is False or not risky:
        return []
    files = f"{name_risky(sorted(risky))} is high-risk ([review].risk_globs)"
    gates = " and ".join(TWO_MODELS)
    if one is None:
        return [f"whether two models did {gates} cannot be told, a name is redacted; {files}"]
    why = said.get("why") or (
        "one combined review" if _combined(it) else "the record does not say why"
    )
    return [f"no second model: {models[0][0]} did both {gates}, and {files}: {why}"]
