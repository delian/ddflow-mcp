"""The effort that is a model-id suffix, not a flag (`[headless] effort_suffix`).

One definition of what the descriptor loader accepts, what a launch refuses and how the model id
is written, shared by ``harnessv2``, ``spawn.plan`` and ``lane_driver``.
"""

from __future__ import annotations

from typing import Any


def descriptor_problem(table: dict) -> str:
    """Why this `[headless]` table's effort_suffix cannot be used; "" when it can (or is absent)."""
    val = table.get("effort_suffix")
    if val in (None, ""):
        return ""
    if not isinstance(val, str) or any(c.isspace() for c in val):
        return "headless.effort_suffix must be a separator such as #"
    if not table.get("model_flag"):
        return "headless.effort_suffix needs headless.model_flag"
    if table.get("effort_flag"):
        return "headless.effort_suffix and effort_flag are two forms: one"
    return ""


def gap(model: str, suffix: str) -> tuple[str, str] | None:
    """(refusal code, why) when an effort cannot be written into ``model``, else None."""
    if not model:
        return "effort_needs_model", f"the effort goes in the model id ({suffix}<effort>): no model"
    if suffix in model:
        return "effort_conflicts_model", f"model {model!r} already carries {suffix}<effort>"
    return None


def refusal(facts: Any, effort: str, model: str) -> tuple[str, str, dict[str, str]] | None:
    """(code, why, the spawn options to change) when a plan cannot pass ``effort`` to the
    worker these ``spawn.facts.Facts`` describe, else None."""
    who, suffix = facts.harness, facts.effort_suffix
    if not (facts.effort_flag or suffix):
        return "effort_unsupported", f"{who} has no effort flag", {"effort": ""}
    if suffix and (no := gap(model, suffix)):
        return no[0], f"{who}: {no[1]}", {"effort": ""} if model else {"model": "<model id>"}
    if facts.effort_values and effort not in facts.effort_values:
        why = f"effort {effort!r} is not one of {list(facts.effort_values)}"
        return "effort_unknown", why, {"effort": facts.effort_values[0]}
    return None


def with_effort(model: str, suffix: str, effort: str) -> str:
    """``model`` carrying ``effort`` after ``suffix``; unchanged when either is empty."""
    return f"{model}{suffix}{effort}" if suffix and effort else model
