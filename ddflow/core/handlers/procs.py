"""The fold of the `proc.*` kinds: the ledger of processes ddflow started (PROC-ledger-reaper).

`services.procs.ledger` reads these events itself (the ledger is a pure function of the log);
nothing in the folded state changes. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def h_proc_record(st: State, ev: Event) -> None:
    """Nothing to fold: the ledger reads these events directly."""


# first writer: services/procs/ledger.py and reaper.py (`ddflow procs`); read by
# `ledger.entries`, folded into nothing
PROCS_HANDLERS = {
    "proc.started": h_proc_record,
    "proc.ended": h_proc_record,
    "proc.reaped": h_proc_record,
}
