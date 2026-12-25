"""Stop a gate run its owner no longer wants, and nothing else (B2ac3666f64).

The command hook refuses `kill` on a live gate run, so a lane needs another way to end its own
superseded one. `cancellable` writes, beside the run's started-marker, who started it, and only
while a termination is turned into a recorded outcome (`running.terminating`); `not_the_owner`
answers whether a caller is that lane; `stop` ends the run.

`stop` signals the owning process ALONE, after reading its identity (pid and start time) again: that
process ends its own children, frees its suite slot and records the outcome, as for any
termination. A descendant left when it is gone is inspected again and killed by itself. A process
whose identity cannot be read is never signalled, only listed.

The owner is a file of its own: an older ddflow refuses a marker with a field it does not know, and
would then see no run at all.

Ports and adapters: a service. Processes are read and signalled through `ProcControl` and listed
through `ProcTable`, time is the `Clock` port, files are read and written through `fsio`; no new port.
"""

from __future__ import annotations

import contextlib
import json
import signal
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ...adapters.clock import Clock
from ...adapters.fsio import read_text
from ...adapters.proccontrol import ProcControl, ProcState
from ...adapters.procscan import ProcTable
from ...infra import fsio
from .running import Marker

#: How long a run may take to end its children and record, and how often that is looked at.
GRACE_S = 30.0
#: How long a process may take to exit once its run is over; a server that ran it does not exit.
EXIT_S = 3.0
POLL_S = 0.2
#: The words of the scheduled whole-suite run, which a gate run may have started: never stopped.
_SCHEDULED = ("ci", "deferred")


@dataclass(frozen=True)
class Owner:
    """Who started a run, or who asks. ``named``: the name was given (`--agent`, `DDFLOW_AGENT`,
    the config), not derived from the tree, which everyone standing there shares."""

    agent: str
    named: bool
    session: str = ""


def _beside(m: Marker, what: str) -> Path:
    return Path(m.path).with_name(f"{m.gate}.{what}.{m.pid}.json")


def _note(m: Marker, what: str, data: dict) -> None:
    fsio.replace_text(_beside(m, what), json.dumps({**data, "pid_start": m.pid_start}), fsync=False)


def _noted(m: Marker, what: str) -> dict:
    """What `_note` wrote for this very process, {} when there is none to be read."""
    try:
        data = json.loads(read_text(_beside(m, what)))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("pid_start") == m.pid_start else {}


@contextlib.contextmanager
def cancellable(m: Marker | None, owner: Owner) -> Iterator[None]:
    """While active the run of ``m`` may be cancelled by ``owner``. To be entered inside
    `running.terminating`, on the main thread: elsewhere no handler stands, and a signal would
    end the process, or the server the run shares, with nothing recorded."""
    if m is None or not m.path:
        yield
        return
    with contextlib.suppress(OSError):  # not written: the run cannot be cancelled, and goes on
        _note(m, "owner", asdict(owner))
    try:
        yield
    finally:
        _beside(m, "owner").unlink(missing_ok=True)


def run_owner(m: Marker) -> Owner | None:
    """Who may cancel ``m``'s run, None when that is not known."""
    d = _noted(m, "owner")
    try:
        return Owner(str(d["agent"]), bool(d["named"]), str(d["session"]))
    except KeyError:
        return None


def not_the_owner(owner: Owner | None, caller: Owner, *, person: bool = False) -> str:
    """Why ``caller`` may not cancel a run of ``owner``, or "". A ``person`` may cancel any run
    whose owner is known."""
    if owner is None:
        return (
            "who started it is not known: it was started by an older ddflow, outside `ddflow gate "
            "run`, inside a shared server, or it is starting or ending right now"
        )
    if person:
        return ""
    if caller.agent != owner.agent:
        return f"it is {owner.agent}'s run, not yours"
    if owner.named and caller.named:
        return ""
    if owner.session and owner.session == caller.session:
        return ""
    return (
        f"the name {owner.agent} comes from the folder, which others share, and the session that "
        "started the run is not this one"
    )


def cancelled_by(m: Marker | None) -> str:
    """Who asked for ``m``'s run to end, "" when nobody did."""
    return str(_noted(m, "cancel").get("by", "")) if m is not None and m.path else ""


def why_ended(m: Marker | None, signame: str) -> str:
    """The reason recorded for a run that a signal ended."""
    if by := cancelled_by(m):
        return f"the run was cancelled by {by} (`ddflow gate cancel`) before its command finished"
    return f"the run was terminated by {signame} before its command finished"


@dataclass
class Stopped:
    #: Whether the signal was sent; not sent when the process is not the run any more, or cannot
    #: be told to be.
    signalled: bool = False
    #: Whether the run is over: its marker is gone, or its process.
    ended: bool = False
    #: Whether the process is gone (a server goes on after its run).
    gone: bool = False
    #: Descendants killed because the run left them.
    killed: list[int] = field(default_factory=list)
    #: Descendants still there: not to be identified, or not to be signalled.
    left: list[int] = field(default_factory=list)


def _over(m: Marker) -> bool:
    """Whether the run is over: it cleared its marker."""
    try:
        read_text(m.path)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        pass  # there, though not to be read
    return False


def _is_still(ctl: ProcControl, pid: int, start: str) -> bool:
    now = ctl.inspect(pid)
    return bool(start) and now is not None and now.start == start


def _below(
    pid: int, ctl: ProcControl, table: ProcTable, spare: Callable[[int], bool]
) -> dict[int, ProcState | None]:
    """The descendants of ``pid`` with their identity (None: not readable). One that is itself a
    registered run (``spare``) or the scheduled suite is left out, with all below it."""
    children: dict[int, list] = {}
    for p in table.snapshot():
        children.setdefault(p.ppid, []).append(p)
    out: dict[int, ProcState | None] = {}
    todo = list(children.get(pid, []))
    while todo:
        p = todo.pop()
        scheduled = any(p.argv[i : i + 2] == _SCHEDULED for i in range(len(p.argv)))
        if p.pid in out or p.pid == pid or scheduled or spare(p.pid):
            continue
        out[p.pid] = ctl.inspect(p.pid)
        todo += children.get(p.pid, [])
    return out


def stop(
    m: Marker,
    ctl: ProcControl,
    table: ProcTable,
    clock: Clock,
    *,
    by: str = "",
    grace_s: float = GRACE_S,
    spare: Callable[[int], bool] = lambda _pid: False,
) -> Stopped:
    """End the run of ``m`` as the module says, and wait up to ``grace_s`` for it."""
    done = Stopped()
    below = _below(m.pid, ctl, table, spare)
    if m.pid == ctl.own_pid() or not _is_still(ctl, m.pid, m.pid_start):
        return done
    if by:
        with contextlib.suppress(OSError):  # the outcome then says SIGTERM alone
            _note(m, "cancel", {"by": by})
    done.signalled = ctl.signal(m.pid, signal.SIGTERM)
    if not done.signalled:
        return done
    until = clock.monotonic() + grace_s
    while True:
        done.gone = not _is_still(ctl, m.pid, m.pid_start)
        if not done.ended and (done.gone or _over(m)):
            done.ended = True
            until = min(until, clock.monotonic() + EXIT_S)
        if done.gone or clock.monotonic() >= until:
            break
        clock.sleep(POLL_S)
    if done.gone:
        _end_leftovers(done, below, ctl, table)
    return done


def _end_leftovers(
    done: Stopped, below: dict[int, ProcState | None], ctl: ProcControl, table: ProcTable
) -> None:
    unsure = []
    for pid, was in sorted(below.items()):
        now = ctl.inspect(pid)
        if was is not None and now is not None:
            if now.start != was.start:
                continue  # the child is gone, another process has its number
            if ctl.signal(pid, signal.SIGKILL):
                done.killed.append(pid)
                continue
        unsure.append(pid)
    if unsure:  # looked at last, so one that ended meanwhile is not said to be there
        alive = {p.pid for p in table.snapshot()}
        done.left += [pid for pid in unsure if pid in alive]
