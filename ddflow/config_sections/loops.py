"""The `[loops]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("loops")
@dataclass
class LoopsConfig:
    """Runtime loop detection — work that repeats instead of finishing."""

    max_claims_per_item: int = knob(
        3,
        doc="How many times an item may be claimed and given up WITHOUT completing before it is reported as thrashing. Expiries (crash recovery) are excluded — only deliberate release/re-claim cycles count, because a crash is a different problem with a different remedy.",
    )
    max_transient_per_item: int = knob(
        10,
        doc="How many times an item's lane may end `transient` (exit 75 or a recorded restart, `[lanes].transient_exit_code`) before it is reported as `repeat_claims` after all. A transient end is not counted by `max_claims_per_item`, so this is the bound that stops a loop of them: an item that keeps being restarted is not finishing. At least 1.",
        check=int_at_least(1),
    )
    max_gate_flaps: int = knob(
        4,
        doc="How many times a gate's verdict may flip between passed and failed on one item before it is reported as flapping. A gate that cannot decide is flaky or measuring a moving target; re-running it will not converge.",
    )
    max_reopens: int = knob(
        2,
        doc="How many times a completed item may be REOPENED (DONE -> OPEN via `item.reopened`, excluding abandoned-item rollbacks and repeated `complete` calls) before it is reported as work that will not stay done — usually a sign the acceptance criteria are not written in the item, so each pass finishes something different.",
    )
    max_repeated_failures: int = knob(
        3,
        doc='How many CONSECUTIVE failed runs of one gate with the SAME output digest on one item are reported as `repeated_failure` (default 3; 0 turns the detector off). A pass, a different output, or a failure with no recorded digest ends the streak; the reviewer gates (rubber_duck, critic) are never counted. It warns in `doctor`, `ddflow loops` and the item\'s brief; with `on_detect = "block"` it also refuses `claim`, and refuses a `gate run` of that gate while the work is byte-for-byte what last failed. The digest is over the raw output, so a gate that prints timings never repeats -- a deterministic summary line is what makes it comparable.',
    )
    max_duplicate_items: int = knob(
        2,
        doc="How many live items may declare exactly the same file globs before that is reported. Two items writing one file cannot run in parallel; whether one re-describes the other is a question for their titles and bodies, not their globs.",
    )
    no_progress_window: int = knob(
        60,
        doc="How many recent events (version-stamp and upgrade bookkeeping events excluded) with NO completion, gate pass or merge count as a stalled queue. Measured in events, not minutes, because an agent that is thinking produces no events and waiting is not looping.",
    )
    wait_cycle: bool = knob(
        True,
        doc="Report a cycle of agents waiting on each other's leases (a lock deadlock) in `doctor`, `status`, `brief` and `lanes advise`, naming the agents, items and files, the holder with the least progress (the victim; on a tie the waiter that has waited least) and the globs it should drop. Off: waits are still recorded, the cycle is not looked for.",
    )
    wait_cycle_shown: int = knob(
        5,
        doc="How many wait cycles, and how many wait alarms, are printed in full; the rest are counted. 0 prints none.",
        check=int_at_least(0),
    )
    wait_alarm_s: int = knob(
        1200,
        doc="Raise a wait alarm in `doctor`, `status`, `brief` and `lanes advise` for a recorded lease wait older than this many seconds when nothing runs on the leases in its way: none shows a live gate, a running job or any progress for as long. A wait in a cycle is the cycle's report instead. Keep it below `[lease].ttl_s`, or a wait nobody asks again lapses first. 0 turns the alarm off.",
        check=int_at_least(0),
    )
    #: warn | block
    on_detect: str = knob(
        "warn",
        doc="'warn' reports loops in `doctor` and `next` and lets work continue; 'block' additionally makes `ddflow claim` REFUSE an item that is already looping, which is the only thing that actually stops an agent spinning on it.",
        choices=("warn", "block"),
        strictest=("block", "claim refuses an item that is looping"),
    )
