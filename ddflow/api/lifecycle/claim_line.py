"""A refused claim's place in line (`waits.queue`) and giving it up once the claim lands.

Part of `ddflow.api.lifecycle`; split from `claim` to keep that module under its size cap."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...infra.log import contention
from ...services import leases as L
from ...services import waits as WT


def _join_line(repo: Path, cfg, agent: str, item: str, waiting_on: list[str], why: str) -> None:
    """A refused claim is a place in line (`waits.queue`). Never fails the refusal."""

    if cfg.lease.waiter_reservation_s <= 0:
        return
    try:
        WT.queue(
            repo,
            agent,
            item,
            waiting_on=waiting_on,
            reason=why,
            window_s=cfg.lease.waiter_reservation_s,
        )
    except (OSError, ValueError, TypeError):
        pass  # advisory: no queue place is better than no refusal


def _leave_line(repo: Path, agent: str, item: str) -> None:
    """The claim landed: the place in line it held is spent."""

    try:
        WT.clear(repo, agent, item)
    except (OSError, ValueError, TypeError):
        pass  # advisory


def _with_notes(out: O.Outcome, notes: list) -> O.Outcome:
    """What claim guards want said about a claim that went ahead, on its answer."""
    if notes:
        out.data["claim_notes"] = [n.as_dict() for n in notes]
    return out


def _prior_lease(it, cfg, me: str):
    """(lease, live): the lease of the item ``it`` as folded, and whether that is a LIVE one of
    ``me``'s. A holder re-claiming its own live lease only renews it."""
    prior = it.lease if it is not None else None
    live = bool(prior and prior.holder == me and prior.live(time.time(), cfg.lease.grace_s))
    return prior, live


def _blocking_items(st, cfg, item: str, want, me: str) -> list[str]:
    """The held items a refused claim of ``item`` is waiting behind: what `waiters` names."""
    it = st.items.get(item)
    if it is None:
        return [item]
    now = time.time()
    clash = L.glob_clash(st, cfg, it, me, list(want if want is not None else it.globs), now)
    return [clash[0]] if clash else [item]


# -- where the time of a slow claim went (B71603d3742: one took five minutes, nothing told why) --


class _Took:
    """The seconds of each step of one claim, and what the log made it wait for."""

    def __init__(self, waits: dict[str, float]) -> None:
        self._from = self._last = CLOCK.monotonic()
        self._waits = waits
        self.steps: dict[str, float] = {}
        #: A claim that takes this many seconds is a slow one (`[log].lock_wait_notice_s`).
        self.over_s = math.inf

    def step(self, name: str) -> None:
        """``name`` ends here."""
        now = CLOCK.monotonic()
        self.steps[name] = self.steps.get(name, 0.0) + now - self._last
        self._last = now

    def told(self, out: O.Outcome) -> O.Outcome:
        """``out``, with where the time went when the claim was a slow one."""
        self.step("answer")
        if slow := self._slow():
            out.data["took"] = slow
            if out.exit != O.OK:
                out.reason = f"{out.reason or ''}\n\n{slow['said']}".lstrip()
        return out

    def _slow(self) -> dict[str, Any]:
        """The record of a claim that took `over_s` or more, else {}."""
        total = self._last - self._from
        if total < self.over_s:
            return {}
        took = {
            "total_s": round(total, 1),
            "steps": {name: round(s, 1) for name, s in self.steps.items()},
            "lock_wait_s": round(self._waits["wait_s"], 1),
            "read_again": int(self._waits["again"]),
        }
        return {**took, "said": _slow_line(took)}


@contextmanager
def _timed() -> Iterator[_Took]:
    with contention() as waits:
        yield _Took(waits)


def _slow_line(took: dict[str, Any]) -> str:
    """``took`` in one line, the dearest step first."""
    steps = sorted(took["steps"].items(), key=lambda kv: -kv[1])
    parts = ", ".join(f"{name} {s:g} s" for name, s in steps if s)
    return (
        f"slow: the claim's own work took {took['total_s']:g} s ({parts}); of that {took['lock_wait_s']:g} s "
        f"waiting for the events lock, and the log was read again {took['read_again']} time(s) "
        "because others wrote meanwhile"
    )
