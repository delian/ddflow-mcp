"""`gate cancel`: a lane ends its own live gate run (B2ac3666f64; decision Qa184a6c963).

Ports and adapters: composes `services.gates.cancel` with the default process, table, clock and
environment adapters; the outcome is recorded by the run itself, or here when it died first.
"""

from __future__ import annotations

import threading
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.env import DEFAULT as ENV
from ...adapters.proccontrol import DEFAULT as PROCESSES
from ...adapters.procscan import DEFAULT as TABLE
from ...core import outcome as O
from ...services import harnessreg as HR
from ...services.gates import cancel as C
from ...services.gates import running as RUN
from ...services.identity import agent_marker
from ...services.procs.ledger import descends
from .._base import _load
from ._query import sweep_dead_runs

#: The name a review of an item runs under, whichever gates it is for (`api.review.gate`).
REVIEW = "review"


def caller(log, cfg) -> C.Owner:
    """The caller as a run's owner is recorded: its name, whether that was given, its session."""
    named = getattr(cfg, "sources", {}).get("agent.id", "default") not in ("default", "derived")
    session = next((v for var in HR.session_env_vars() if (v := (ENV.get(var) or "").strip())), "")
    return C.Owner(log.agent_id, named, session)


def may_be_cancelled(marker: RUN.Marker | None, log, cfg) -> AbstractContextManager[None]:
    """While active `cancel` may end this run. To be entered while `RUN.terminating` catches a
    signal, which it does on the main thread only: a run inside a shared server is nobody's."""
    if marker is None or threading.current_thread() is not threading.main_thread():
        return nullcontext()
    return C.cancellable(marker, caller(log, cfg))


def cancel(repo: Path, item: str, gate: str, *, agent: str = "") -> O.Outcome:
    """End the caller's own live run of ``gate`` on ``item``. Its outcome is `unavailable`, with
    who cancelled it: never a pass, never a failure of the work."""
    repo = Path(repo)
    log, cfg, st = _load(repo, agent)
    runs = [m for m in RUN.live_runs(repo, item) if m.gate == gate]
    if not runs:
        what = "" if item in st.items else f"no such item {item!r}; "
        also = (
            f". The item is being reviewed: `ddflow gate cancel {item} {REVIEW}` ends that whole "
            "review, for every gate it is for"
            if gate != REVIEW and any(m.gate == REVIEW for m in RUN.live_runs(repo, item))
            else ""
        )
        return O.nothing(
            "gate.cancel",
            f"{what}no run of {gate} on {item} is going on this host: nothing to cancel{also}",
            gate=gate,
        )
    me, person = caller(log, cfg), not agent_marker(agent)
    whys = [_why_not(m, me, person) for m in runs]
    if all(whys):
        m = runs[0]
        return O.refused(
            "gate.cancel",
            f"not cancelling the run of {gate} on {item} (pid {m.pid}, since {m.at}): {whys[0]}. "
            "It ends by itself; ask its owner or the operator if it must end now.",
            gate=gate,
        )
    mine = [m for m, why in zip(runs, whys, strict=True) if not why]
    others = [m.pid for m, why in zip(runs, whys, strict=True) if why]
    return _ended(repo, agent, item, gate, [_stop(repo, m, me.agent) for m in mine], others)


def _why_not(m: RUN.Marker, me: C.Owner, person: bool) -> str:
    if m.pid == PROCESSES.own_pid() or descends(PROCESSES, PROCESSES.own_pid(), {m.pid}):
        return "this call comes from inside that run; end the command instead"
    return C.not_the_owner(C.run_owner(m), me, person=person)


def _stop(repo: Path, m: RUN.Marker, by: str) -> tuple[RUN.Marker, C.Stopped]:
    done = C.stop(
        m,
        PROCESSES,
        TABLE,
        CLOCK,
        by=by,
        spare=lambda pid: _is_a_run(repo, pid),
    )
    return m, done


def _is_a_run(repo: Path, pid: int) -> bool:
    """Whether ``pid`` is a registered run of its own; one that cannot be told is taken for one."""
    try:
        return RUN.gate_run_for_pid(repo, pid) is not None
    except RUN.UnreadableMarker:
        return True


def _ended(
    repo: Path, agent: str, item: str, gate: str, stopped: list, others: list[int]
) -> O.Outcome:
    sweep_dead_runs(repo, agent, item, gate)  # a run that died before it could record
    left = sorted({pid for _m, d in stopped for pid in d.left})
    data = {
        "gate": gate,
        "pids": [m.pid for m, _d in stopped],
        "killed": sorted({pid for _m, d in stopped for pid in d.killed}),
        "left": left,
        "others": others,  # runs of this gate that are not the caller's, still going
    }
    if unsure := [m.pid for m, d in stopped if not d.signalled]:
        return O.nothing(
            "gate.cancel",
            f"nothing was signalled: pid {unsure[0]} can no longer be told to be the run of {gate} "
            f"on {item}. Look again with `ddflow gate status {item}`.",
            **data,
        )
    going = [m.pid for m, d in stopped if not d.ended]
    if going:
        return O.nothing(
            "gate.cancel",
            f"asked the run of {gate} on {item} (pid {going[0]}) to end; it had not after "
            f"{C.GRACE_S:g}s. Look again with `ddflow gate status {item}`.",
            **data,
        )
    # a review records each of its gates itself: partial where a reviewer had finished some
    outcome = "cancelled" if gate == REVIEW else "unavailable"
    return O.ok("gate.cancel", outcome=outcome, **data)
