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
#: How that part begins when the window was written.
ENABLED = "enabled"


#: What each rule of the choice lets an agent do, for the person who decides: the act and its limit.
ALLOWS = {
    "claim_unavailable": "take over an item from an agent whose lease has run out",
    "complete_unavailable": "complete an item although required checks could not run, ran only in "
    "part or were skipped (never over a check that failed)",
    "skip_after_unavailable": "skip a failed review whose reviewer could not be reached {runs} times",
    "accept_baseline_red": "accept a check that is red only from tests that already fail on the base "
    "branch",
}


def description(cfg: Config) -> str:
    """The choice in the person's words: what it allows, for whom, how long, how often, the way out.
    A rule whose command is not in `[approvals].standing_verbs` never fires, so it is not claimed."""
    on = [r for r in WINDOW_CHOICE_POLICY if PO.RULES[r].verb in cfg.approvals.standing_verbs]
    acts = "; ".join(
        f"{ALLOWS[r].format(runs=cfg.approvals.policy_unavailable_runs)} ({PO.RULES[r].verb})"
        for r in on
    )
    others = [r for r in cfg.approvals.policy if r not in WINDOW_CHOICE_POLICY]
    woken = (
        f" Other standing rules that are on now may act too: {', '.join(others)}." if others else ""
    )
    return (
        f"Approve this command. Also, for {WINDOW_CHOICE_HOURS} hours from now, let every agent in "
        f"this project do these without asking you, each at most {cfg.approvals.policy_max_uses} "
        f"times for one item: {acts}.{woken} Each use is listed in `ddflow approvals log`. To end it "
        "sooner, run `ddflow config --set approvals.policy '[]'` in your own terminal."
    )


def window_part(message: str) -> str:
    """What a successful `attest` message says of the standing window, or "" when that was not
    the choice: whether it is open now, or why it is not."""
    return message.partition(WINDOW_SEP)[2]


def window_now(state, cfg: Config, now: float) -> tuple[bool, str]:
    """Whether the standing window is open at ``now``, and that in words, for an answer that chose
    it: read from the EFFECTIVE config and the answers. `attest` writes one layer, which another
    may override, and its message is gone for an answer it took earlier."""
    until = PO.window_until(state, cfg)
    if set(WINDOW_CHOICE_POLICY) <= set(cfg.approvals.policy) and now < until:
        return True, f"open until {clock.iso_at(until, timespec='seconds')}"
    return False, "chosen with this answer, but not open now"
