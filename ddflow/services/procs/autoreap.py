"""The automatic reap pass (PC-reap-pass): `[procs].reap = auto`, run by `ddflow cleanup --apply`.

`ddflow procs --reap` stops orphans when a person asks. This is the same reaper (`reaper.reap`:
ledger-only, the identity re-read right before every signal, `[procs].max_per_pass` stops per
pass, each stop recorded as `proc.reaped`) run without being asked, but only when the operator
has chosen `auto`. In any other mode (`request`, the default, and `off`) it does nothing and does
not even read the ledger. When it stopped, closed or could not stop something it TELLS (`tell`) in one line per
process, so an unattended stop is never silent. Nothing here looks at a process by its name.

Ports and adapters: no new port. It reuses `ProcControl` (`adapters/proccontrol.py`, fake
`FakeProcControl`), `Clock` (`adapters/clock.py`) and the event log through `ledger.Appender`.
This module is the service layer (when to run, what to say); the reaping is `reaper.reap`, and
`api/cleanup_procs.py` is the surface layer that picks the host adapters and delivers the message.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ...adapters.clock import Clock
from ...adapters.proccontrol import ProcControl
from . import ledger as L
from . import model as M
from . import reaper as R

AUTO = "auto"


@dataclass
class PassResult:
    ran: bool = False
    outcomes: list[R.Outcome] = field(default_factory=list)
    text: str = ""


def policy_of(cfg: Any) -> R.Policy:
    p = cfg.procs
    return R.Policy(
        grace_s=float(p.grace_s), max_per_pass=p.max_per_pass, max_age_s=float(p.max_age_s)
    )


def _line(o: R.Outcome) -> str:
    cmd = " ".join(o.entry.argv)[:60]
    return f"  {o.entry.id}  pid {o.entry.pid}  {o.result}  {cmd}  ({o.reason})"


def run_pass(
    log: L.Appender,
    cfg: Any,
    table: ProcControl,
    clock: Clock,
    tell: Callable[[str], None],
) -> PassResult:
    """One bounded pass when `[procs].reap` is `auto`; otherwise nothing at all."""
    if cfg.procs.reap != AUTO:
        return PassResult()
    open_ = [e for e in L.entries(log.read_all()).values() if e.state == M.RUNNING]
    policy, now = policy_of(cfg), clock.wall()
    outs = R.reap(log, table, clock, policy, open_, now=now)
    done = {o.entry.id for o in outs}
    # orphans the bound kept from this pass: read after the reap, so the stopped ones are gone
    later = [a.entry for a in R.report(open_, table, policy, now=now) if a.verdict == R.ORPHAN]
    deferred = [e for e in later if e.id not in done]
    if not outs:
        return PassResult(ran=True)
    n = {k: sum(o.result == k for o in outs) for k in {o.result for o in outs}}
    stopped = n.get(R.TERMINATED, 0) + n.get(R.KILLED, 0)
    closed = n.get(R.GONE, 0) + n.get(R.RECYCLED, 0)
    left = n.get(R.SURVIVED, 0) + n.get(R.REFUSED, 0) + n.get(R.MISMATCH, 0) + len(deferred)
    head = (
        f"ddflow's automatic reap pass ([procs].reap = auto, at most {cfg.procs.max_per_pass} "
        f"stops per pass): {stopped} stopped, {closed} ledger entr{'y' if closed == 1 else 'ies'} "
        f"closed, {left} left running"
    )
    rest = [f"  {e.id}  pid {e.pid}  deferred  (over the bound; the next pass)" for e in deferred]
    text = "\n".join([head, *map(_line, outs), *rest])
    try:
        tell(text)
    except (OSError, ValueError):  # advisory: a stop that already happened is never undone by this
        pass
    return PassResult(ran=True, outcomes=outs, text=text)
