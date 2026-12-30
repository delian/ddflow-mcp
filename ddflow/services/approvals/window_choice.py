"""The "approve + standing window" answer: what it switches on, and what is said of it afterwards.

`harness.attest` offers and applies the choice; `approvals settle` reports what became of it."""

from __future__ import annotations

from typing import Any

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


#: What each standing rule lets an agent do, for the person who decides: the act and its limit.
ALLOWS = {
    "claim_unavailable": "take over an item from an agent whose lease has run out",
    "complete_unavailable": "complete an item although required checks could not run, ran only in "
    "part or were skipped (never over a check that failed)",
    "skip_after_unavailable": "skip a failed review whose reviewer could not be reached {runs} times",
    "skip_exhausted_rounds_triaged": "skip a failed review whose rounds are used up and whose every "
    "finding has a verdict (you are told of each)",
    "accept_baseline_red": "accept a check that is red only from tests that already fail on the base "
    "branch",
    "pins_snapshot": "re-record a snapshot of expected behaviour, for a small change inside the "
    "item's own files",
    "pins_regenerate": "re-record a generated file you listed, once for an item",
    "review_delta_triaged": "run one more review of only what changed since the last one, when the "
    "review rounds are used up, every finding has a verdict and each confirmed one has a later commit "
    "(at most {delta_rounds} for an item and gate, never a pass; you are told of each)",
}
#: The layers above the committed file the choice is written to: a value from one of them wins.
_ABOVE_FILE = ("local", "env")


def _after(cfg: Config, knob: str, chosen: Any) -> Any:
    """What `[approvals].<knob>` is once the choice wrote ``chosen`` to the committed file."""
    own = cfg.sources.get(f"approvals.{knob}", "").startswith(_ABOVE_FILE)
    return getattr(cfg.approvals, knob) if own else chosen


def description(cfg: Config) -> str:
    """The choice in the person's words: what it allows, for whom, how long, how often, the way out.
    It tells the rules that will be on, which are the machine's own where that sets them, less
    those whose command `[approvals].standing_verbs` does not list: they never fire."""
    rules = _after(cfg, "policy", WINDOW_CHOICE_POLICY)
    on = [r for r in rules if r in PO.RULES and PO.RULES[r].verb in cfg.approvals.standing_verbs]
    if not on:
        return "Approve this command. Nothing more: this project's settings switch every rule off."
    runs = cfg.approvals.policy_unavailable_runs
    rounds = cfg.approvals.policy_review_delta_rounds
    acts = "; ".join(
        f"{ALLOWS[r].format(runs=runs, delta_rounds=rounds)} ({PO.RULES[r].verb})"
        for r in on
    )
    hours = _after(cfg, "standing_window_s", WINDOW_CHOICE_HOURS * 3600) / 3600
    held = cfg.sources.get("approvals.policy", "")
    way = "run `ddflow config --set approvals.policy '[]'"
    way += f"{' --local' if held.startswith('local') else ''}` in your own terminal"
    if held.startswith("env"):
        # empty, not removed: that would uncover the list the choice writes
        way = "set `DDFLOW_APPROVALS_POLICY='[]'` where ddflow's agents run (do not remove it)"
    return (
        f"Approve this command. Also, for {hours:g} hours from now, let every agent in this project "
        f"do these without asking you, each at most {cfg.approvals.policy_max_uses} times for the "
        f"same item and target: {acts}. Each use is listed in `ddflow approvals log`. To end it "
        f"sooner, {way}."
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
