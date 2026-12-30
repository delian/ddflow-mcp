"""Does a lane whose lease ran out, or whose session ended, still work? (B-lane-shown-stopped-while-working)

A lapsed lease and an ended session are only signs of a stop. A lane that was resumed and spends
approvals, reviews or runs gates without renewing its lease works, and whoever reads "stopped"
starts a second agent in its worktree. So what the lane itself wrote afterwards decides:

* its lease ran out: any work it wrote within the stale time, and after the last release or expiry
  somebody recorded;
* its session ended: only what an agent starts (a prompt, a gate's start), after that end. A gate
  that was running in the background reports its outcome later and proves nothing. A new claim or
  a renewal is not counted here: the ledger reads it from the lease itself;
* either way: a process recorded for its item that still runs (`Work.running_since`, the
  caller's probe).

A run end the supervisor recorded (`lane.ended`) is no sign but a fact. Only what is started after
it, by an agent or as a process (`Work.begun_at`), shows another run; `ledger._proven_run_end`
asks for that.
Unknown event kinds count as work: a lane wrongly shown working costs a wait, one wrongly shown
stopped costs the work of two agents.

Pure: events and times are arguments. Ports and adapters: none.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ...core.clock import epoch
from ...core.events import Event

#: What settles an item after its run: done from outside, or left to the end. Work, but no new run.
_SETTLING = ("item.", "merge.", "worktree.merged", "worktree.removed")
#: What a run writes when it finishes, beside a gate's outcome: it was started long before.
_FINISHED = (
    "ci.result",
    "job.ended",
    "gate.out_of_order",
    "bug.run_passed",
    "bug.stopped_failing",
    "ddflow.",  # the version stamps of any command, a background one's too
)
#: What is written about a lane, or by a machine under its name: no sign that it works.
_BOOKKEEPING = (
    "session.ended",
    "lane.",  # its end, its exit report, its queue
    "lease.",  # a renewal moves the lease itself; a release or expiry is an end
    "item.paused",
    "controller.",
    "task.updated",  # stamps and settled fields
    "cadence.",
)
#: Of the `ask.` events only these are the lane's own: an answer is a person's or a rule's act.
_ASKS = ("ask.requested", "ask.advised", "ask.consumed", "ask.returned", "ask.withdrawn")


@dataclass
class Work:
    """The newest work of one lane: anything, and what only an agent starts."""

    any_ts: str = ""
    begun_ts: str = ""
    #: What it held or did something with -> when last. What is long ago it no longer works on.
    touched: dict[str, str] = field(default_factory=dict)
    running_since: float = 0.0  #: start of the newest process running for its item (0: none)

    def begun_at(self) -> float:
        """When it last started something: an event says so, or a process that runs (a review
        writes no event at its start)."""
        return max(epoch(self.begun_ts), self.running_since)


def touch(work: Work, e: Event) -> None:
    """Count ``e`` as the lane having to do with its subject: work, or its lease on it."""
    work.touched[e.subject] = max(work.touched.get(e.subject, ""), e.ts)


def note(work: Work, e: Event, outcomes: tuple[str, ...]) -> None:
    """Count ``e``, written by the lane itself. ``outcomes``: the kinds that end a gate's run."""
    if e.kind.startswith(_BOOKKEEPING) or (e.kind.startswith("ask.") and e.kind not in _ASKS):
        return
    touch(work, e)
    work.any_ts = max(work.any_ts, e.ts)
    if e.kind not in outcomes and not e.kind.startswith(_SETTLING + _FINISHED):
        work.begun_ts = max(work.begun_ts, e.ts)


def still_works(
    work: Work,
    *,
    session_ended_at: float,
    lease_ended_at: float,
    now: float,
    stale_after_s: float,
) -> bool:
    """Whether the lane works although its lease ran out or its session ended at
    ``session_ended_at`` (0: it did not). ``lease_ended_at``: the last release or expiry on
    record (0: none). Whoever recorded it looked, so only work after it counts."""
    newest = epoch(work.begun_ts if session_ended_at else work.any_ts)
    if newest > max(session_ended_at, lease_ended_at) and now - newest < stale_after_s:
        return True
    return bool(work.running_since)
