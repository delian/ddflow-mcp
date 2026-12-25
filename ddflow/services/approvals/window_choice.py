"""The "approve + standing window" answer: what it switches on, and what is said of it afterwards.

`harness.attest` offers and applies the choice; `approvals settle` reports what became of it."""

from __future__ import annotations

from ...config import Config
from ...core import clock
from . import policy as PO

#: The "approve + standing window" choice: how long it opens the window (hours, the window's
#: cap) and which generic standing rules it switches on. It is COUNT-independent of the
#: retry-threshold knob: this is the operator's IN-QUESTION opt-in, the retry rule is the
#: ask-refused-count fallback.
WINDOW_CHOICE_HOURS = 24
WINDOW_CHOICE_POLICY = (
    "complete_unavailable",
    "claim_unavailable",
    "skip_after_unavailable",
    "accept_baseline_red",
)


#: Between who answered and what became of the standing window, in a successful `attest` message.
WINDOW_SEP = "; standing window: "


def window_part(message: str) -> str:
    """What a successful `attest` message says of the standing window, or "" when that was not
    the choice: whether it is open now, or why it is not."""
    return message.partition(WINDOW_SEP)[2]


def window_now(state, cfg: Config, now: float) -> str:
    """Whether the standing window is open at ``now``, for an answer that chose it earlier: read
    from the config and the answers, since the message that said it then is gone."""
    until = PO.window_start(state, cfg) + cfg.approvals.standing_window_s
    if set(WINDOW_CHOICE_POLICY) <= set(cfg.approvals.policy) and now < until:
        return f"open until {clock.iso_at(until, timespec='seconds')}"
    return "chosen with this answer, but not open now"
