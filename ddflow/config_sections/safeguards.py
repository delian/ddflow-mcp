"""The `[safeguards]` section: the safeguard record kind's defaults and limits.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _trigger_ok(value: object) -> str:
    from ..core import safeguards as S

    return (
        ""
        if isinstance(value, str) and S.trigger_valid(value)
        else (f"must be one of {', '.join(S.TRIGGERS)} or gate:<id>")
    )


def _actions_ok(value: object) -> str:
    from ..core import safeguards as S

    if isinstance(value, list) and all(a in S.ACTIONS for a in value):
        return ""
    return f"must be a list of actions from {', '.join(S.ACTIONS)}"


@declare("safeguards")
@dataclass
class SafeguardsConfig:
    """Safeguards (D-safeguards), `[safeguards]`: short controls delivered at a door."""

    default_trigger: str = knob(
        "session_start",
        doc="The trigger a safeguard gets when it is filed without one: session_start, claim, dispatch, pre_tool, pre_commit, merge, or gate:<gate id>.",
        check=_trigger_ok,
    )
    max_text_chars: int = knob(
        600,
        doc="Longest `text` a safeguard may carry, in characters. A safeguard is injected into an agent's context, so it stays short; the detail lives in the rule, decision or lesson it cites.",
        check=int_at_least(1),
    )
    door_max_chars: int = knob(
        2000,
        doc="Most characters of safeguard text one door (a session start, a claim, a dispatch brief) injects in total; the rest is cut with a visible count, never silently.",
        check=int_at_least(1),
    )
    agent_actions: list[str] = knob(
        factory=lambda: ["inject", "consult", "require_ack"],
        doc="The actions an AGENT may file a safeguard with (the operator files any). Only the stricter-on-the-agent kinds that cannot lock others out by default: inject, consult, require_ack. Add require_approval, cap or refuse to let agents file those; [] stops agents filing safeguards.",
        check=_actions_ok,
    )
