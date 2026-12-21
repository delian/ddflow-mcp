"""The thin actor of the unattended resumer: read the facts, plan, and in ``auto`` adopt, launch, record (AD-unattended-resumer).

Ports (the actor knows no repository, process or clock): ``LaneRegistry`` reads the facts and does
the fenced adopt (a compare-and-swap on the owner epoch, so a second controller that read the same
epoch loses and launches nothing); ``Launcher`` starts the agent under the lane's own name (it
refuses a live lane; ddflow signals nothing); ``Ledger`` records one decision row per verdict.
Only ``auto`` acts; ``off`` and ``advise`` write and start nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, Protocol

from ...adapters.clock import Clock
from . import resume as RS

ACTOR = "autodrive"


class LaneRegistry(Protocol):
    def exclusive(self) -> AbstractContextManager[bool]:
        """One controller at a time reads, adopts and launches (it yields False when the lock is
        not obtained: the tick then does nothing). Shared with `dispatch --launch`, so the lane cap
        is judged and spent in one step."""
        ...

    def facts(self) -> tuple[Sequence[RS.Candidate], RS.World]: ...

    def adopt(self, lane: str, epoch: int) -> tuple[bool, str]: ...

    def paused(self) -> bool:
        """Dispatch is paused, or its state cannot be verified (read fresh, fail closed)."""
        ...

    def live(self) -> int:
        """Lanes running right now, read fresh (another controller may have started one since `facts`)."""
        ...


class Launcher(Protocol):
    def launch(self, lane: str, item: str) -> tuple[bool, str]: ...


class Ledger(Protocol):
    def record(self, row: Mapping[str, Any]) -> None: ...


def _row(v: RS.Verdict, outcome: str, reason: str, mode: str) -> dict[str, Any]:
    return {
        "lane": v.lane, "item": v.item, "epoch": v.epoch, "class": v.cls, "outcome": outcome,
        "reason": reason[:200], "mode": mode, "actor": ACTOR,
        "attempt": v.attempt if outcome != "skipped" else 0,  # only a started or failed launch is an attempt
    }  # fmt: skip


def _free(v: RS.Verdict) -> RS.Verdict:
    return RS.Verdict(**{**v.__dict__, "attempt": 0})


def run(
    registry: LaneRegistry, launcher: Launcher, ledger: Ledger, clock: Clock, policy: RS.Policy
) -> list[RS.Verdict]:
    """One tick. Returns the verdicts; in ``auto`` each skipped or resumed lane is recorded."""
    if policy.mode == "off":
        return []
    with registry.exclusive() as got:
        return _tick(registry, launcher, ledger, policy) if got else []


def _tick(
    registry: LaneRegistry, launcher: Launcher, ledger: Ledger, policy: RS.Policy
) -> list[RS.Verdict]:
    cands, world = registry.facts()
    verdicts = RS.plan(cands, world, policy)
    if policy.mode != "auto":
        return verdicts
    started_here = 0
    for v in verdicts:
        if v.action == RS.SKIP:
            ledger.record(_row(v, "skipped", v.reason, policy.mode))
            continue
        if registry.paused():  # a pause may have been recorded since the plan was read
            ledger.record(
                _row(
                    _free(v), "skipped", "dispatch was paused since the plan was read", policy.mode
                )
            )
            continue
        if (
            max(registry.live(), world.live + started_here) >= policy.lane_cap
        ):  # re-read: the cap is a shared fact
            ledger.record(
                _row(
                    _free(v),
                    "skipped",
                    f"lane cap {policy.lane_cap} reached since the plan was read",
                    policy.mode,
                )
            )
            continue
        ok, why = registry.adopt(v.lane, v.epoch)
        if not ok:  # a peer controller took it first: nothing is launched, no attempt is spent
            ledger.record(_row(_free(v), "skipped", why, policy.mode))
            continue
        started_here += 1
        started, detail = launcher.launch(v.lane, v.item)
        ledger.record(_row(v, "started" if started else "failed", detail, policy.mode))
    return verdicts
