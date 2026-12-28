"""One way to ask the scheduler what is ready: `plan_for`.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here.

`plan()` takes five optional arguments and ten call sites once filled them differently:
`next` and `wait` passed the waiters' reservation hold and the parallelism limit, `status`
and `brief` the limit only, the progress line and the doctor neither. So `status` and
`brief` could call "ready" an item `next` held back for a waiter. `plan_for` fills them
once, and a caller says WHY it asks (``purpose``); the differences left are the named ones.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...core.schedule import plan
from ...services import flowstate as FL
from .._base import events_or_read
from .reservations import _reservation_hold, _with_running

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from ...config import Config
    from ...core.flowcontrol import Decision
    from ...core.model import Event, State
    from ...core.schedule import Plan

#: Why a caller asks (``plan_for(purpose=...)``).
#: ``offer``: the offer an agent acts on (`next`, `wait`). ``view``: a report of that same
#: offer (`brief`, `workflow_state`; `status` follows) -- the same answer, so a report never calls
#: ready what `next` withholds. ``structure``: the queue's shape only (`doctor`'s cycles
#: and blockers), with no reservations and no parallelism limit.
PURPOSES: tuple[str, ...] = ("offer", "view", "structure")


def limit_now(
    repo: Path,
    log,
    cfg: Config,
    st: State,
    events: Callable[[], Sequence[Event]] | Sequence[Event] | None = None,
) -> Decision:
    """The parallelism limit in force for ``st``, its rates taken from the events ``st`` was
    folded from: the same loaded version, and never a read of the log of its own. Only a State
    folded elsewhere, with no ``events`` given, reads it, and only when a rate is asked for."""
    return FL.limit_for(
        repo, cfg, st, (lambda: events_or_read(log, st)) if events is None else events
    )


def plan_for(  # noqa: PLR0913 -- each keyword is one planner facet `next`/`brief`/`wait` share
    repo: Path,
    log,
    cfg: Config,
    st: State,
    *,
    purpose: str,
    kind: str = "task",
    phase: str = "",
    agent: str = "",
    now: float | None = None,
    events: Callable[[], Sequence[Event]] | Sequence[Event] | None = None,
    phase_only: bool = False,
    tags: Sequence[str] = (),
) -> Plan:
    """The ready set for ``purpose``, computed with the caller's identity (``agent``, else
    the configured id, else the log's), the reservation hold and the parallelism limit."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown plan purpose {purpose!r}: one of {', '.join(PURPOSES)}")
    me = agent or cfg.agent.id or log.agent_id
    if purpose == "structure":
        return plan(st, cfg, kind=kind, phase=phase, now=now, agent=me)
    return plan(
        _with_running(repo, st, cfg, now),
        cfg,
        kind=kind,
        phase=phase,
        now=now,
        agent=me,
        hold=_reservation_hold(repo, st, cfg, me, now),
        parallel=limit_now(repo, log, cfg, st, events),
        with_deps=bool(phase) and not phase_only,
        tags=tags,
    )


def plan_for_offer(
    repo: Path,
    log,
    cfg: Config,
    st: State,
    *,
    kind: str,
    phase: str,
    agent: str,
    now: float | None = None,
    phase_only: bool = False,
    tags: Sequence[str] = (),
) -> Plan:
    """The ``purpose="offer"`` plan ``next`` and ``pull`` must agree on, in one copy.

    Both ``ready.next_`` and ``pull.next_lane`` build the offer an agent acts on; the
    answer is one line at each site, so the `duplicate_code_clusters` ratchet does not
    count the same 12-line call twice. ``now`` is optional because ``next_`` lets the
    planner take its own absent clock as "now".
    """
    return plan_for(
        repo,
        log,
        cfg,
        st,
        purpose="offer",
        kind=kind,
        phase=phase,
        agent=agent,
        now=now,
        phase_only=phase_only,
        tags=tags,
    )


def alternatives_offer(repo: Path, log, cfg: Config):
    """What a refused claim names as "you could take instead": the first five of the offer
    `next` makes now, in its order, for the items of the refused item's kind, minus the
    refused one. Handed to
    `services.leases.acquire(offer=...)`, which cannot compute it (it needs the repository
    for the waiters' reservations and the load). Computed only when a claim is refused."""

    def offer(state: State, item_id: str, holder: str, now: float) -> list[str]:
        refused = state.items.get(item_id)
        p = plan_for(
            repo,
            log,
            cfg,
            state,
            purpose="offer",
            kind=refused.kind if refused else "task",
            agent=holder,
            now=now,
        )
        return [it.id for it in p.ready if it.id != item_id][:5]  # in `next`'s own order

    return offer
