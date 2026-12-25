"""Letting an old worker go without losing the calls it still serves.

Stdlib only, no clocks of its own: every wait is a bounded `Condition.wait` on the shim's lock.
A replaced worker is told to `drain`: it refuses new requests, finishes what it runs and exits.
It is killed only when nothing is lost by it (it owes no answer and still did not exit within
`drain_timeout_s`), when it can no longer be talked to, or when a call has kept it for
`retire_max_s`. Each one may hold gigabytes, so at most `retiring_max` keep serving at a time:
at that cap a busy current worker is not replaced until one of them is gone (`room`).
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from . import proto as WP
from .child import Worker
from .wire import log

if TYPE_CHECKING:
    from .shim import Shim

DRAINED, KILLED, RETIRING = "drained", "killed", "retiring"


def _serves(shim: Shim, w: Worker) -> bool:
    """Whether `w` still owes an answer (a cancelled call counts: its work still runs)."""
    return any(entry[3] is w for entry in shim.pending.values())


def room(shim: Shim) -> bool:
    """Whether the current worker may be replaced now. An idle one always may: it exits at once."""
    with shim.lock:
        cur = shim.worker
        if cur is None or cur.dead or not _serves(shim, cur):
            return True
        return sum(not w.dead for w in shim.retiring) < shim.lim["retiring_max"]


def retire(shim: Shim, old: Worker) -> str:
    """Drain `old` (already in `shim.retiring`); what became of it within `drain_timeout_s`. One
    that still serves a call then is left to it, watched by a thread of its own."""
    told = old.send(WP.drain())
    with shim.cv:
        if told:
            shim.cv.wait_for(lambda: old.dead, timeout=shim.lim["drain_timeout_s"])
        busy = told and not old.dead and _serves(shim, old)
    if busy:
        log("swap: the old worker still serves a call and is left to finish it")
        threading.Thread(
            target=_watch, args=(shim, old), name="ddflow-shim-retire", daemon=True
        ).start()
        return RETIRING
    return _let_go(shim, old)


def _watch(shim: Shim, old: Worker) -> None:
    with shim.cv:
        shim.cv.wait_for(
            lambda: old.dead or not _serves(shim, old), timeout=shim.lim["retire_max_s"]
        )
        if not old.dead and not _serves(shim, old):  # answered everything: now it exits
            shim.cv.wait_for(lambda: old.dead, timeout=shim.lim["drain_timeout_s"])
    _let_go(shim, old)


def _let_go(shim: Shim, old: Worker) -> str:
    """Collect `old`, killing it first if it has not exited (its reader then answers whatever it
    still held with `worker_lost`)."""
    state = DRAINED if old.dead else KILLED
    if state == KILLED:
        old.kill()
        log("swap: the old worker did not exit in time and was killed")
    old.reap()
    with shim.lock:
        if old in shim.retiring:
            shim.retiring.remove(old)
    return state


def shutdown(shim: Shim) -> None:
    """The client is gone: every worker gets the one `drain_timeout_s` to finish, then ends."""
    shim.restart.close()
    with shim.lock:
        current, workers = shim.worker, list(shim.retiring)
    if current is not None:
        workers.append(current)
        if not current.dead and not current.send(WP.drain()):
            current.kill()
    with shim.cv:
        shim.cv.wait_for(lambda: all(w.dead for w in workers), timeout=shim.lim["drain_timeout_s"])
    late = [w for w in workers if not w.dead]
    for w in late:
        w.kill()
    for w in late:
        w.reader.join(5)
    for w in workers:
        w.reap()
