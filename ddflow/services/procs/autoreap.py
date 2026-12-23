"""The automatic reap pass (PC-reap-pass): `[procs].reap = auto`, run by `ddflow cleanup --apply`.

`ddflow procs --reap` stops orphans when a person asks. This is the same reaper (`reaper.reap`:
ledger-only, the identity re-read right before every signal, `[procs].max_per_pass` stops per
pass, each stop recorded as `proc.reaped`) run without being asked, but only when the operator
has chosen `auto`. In any other mode (`request`, the default, and `off`) it does nothing and does
not even read the ledger. When it stopped or closed something it TELLS (`tell`) in one line per
process, so an unattended stop is never silent. Nothing here looks at a process by its name.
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
    outs = R.reap(log, table, clock, policy_of(cfg), open_, now=clock.wall())
    acted = [o for o in outs if o.result in (R.TERMINATED, R.KILLED, R.SURVIVED, R.REFUSED)]
    closed = [o for o in outs if o.result in (R.GONE, R.RECYCLED)]
    if not outs:
        return PassResult(ran=True)
    head = (
        f"ddflow reaped {len(acted)} orphaned process(es) of its own ledger"
        f" and closed {len(closed)} entr{'y' if len(closed) == 1 else 'ies'}"
        f" ([procs].reap = auto, at most {cfg.procs.max_per_pass} per pass)"
    )
    text = "\n".join([head, *map(_line, outs)])
    if acted:
        tell(text)
    return PassResult(ran=True, outcomes=outs, text=text)
