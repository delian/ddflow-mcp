"""Record and fold the `proc.*` events: the ledger of processes ddflow started.

A writer takes what the KERNEL says about the process (`ProcControl.inspect`), not what the
caller claims, so the identity pair is never invented. The ledger is a pure function of the
log (`entries`); nothing is kept anywhere else.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from ...adapters.digest import content_digest
from ...adapters.proccontrol import ProcControl
from ...core import clock as CK
from ...core.events import Event
from . import model as M

STARTED = "proc.started"
ENDED = "proc.ended"
REAPED = "proc.reaped"


@dataclass(frozen=True)
class Bounds:
    """How much of a record is kept: the argument count, the characters of each argument and
    of a reason. A bound on what the log grows by, not a privacy filter."""

    argv_kept: int = 64
    arg_chars: int = 400
    reason_chars: int = 300
    hops: int = (
        64  # how far up the parent chain `register` looks for a process the caller answers for
    )


BOUNDS = Bounds()


def argv_digest(argv: Sequence[str]) -> str:
    """A digest of the whole command line: what the reaper compares a live process by. The log
    redacts the displayed argv (a command line may hold a token), so it cannot be compared."""
    return content_digest("\0".join(argv), errors="surrogatepass")[:24]


def clip_argv(argv: Sequence[str]) -> tuple[str, ...]:
    """``argv`` as the ledger keeps it: the same cut when recording and when comparing, so a
    long command line is not mistaken for a changed one."""
    return tuple(a[: BOUNDS.arg_chars] for a in argv[: BOUNDS.argv_kept])


class LedgerError(ValueError):
    """A record the ledger refuses; the message says why."""


class Appender(Protocol):
    def append(
        self, kind: str, subject: str, data: dict[str, Any] | None = None, **kw: Any
    ) -> Event: ...


def _int(d: dict[str, Any], key: str) -> int:
    v = d.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _str(d: dict[str, Any], key: str) -> str:
    v = d.get(key)
    return v if isinstance(v, str) else ""


def record_started(  # noqa: PLR0913 -- one keyword per field of the record/command
    log: Appender,
    table: ProcControl,
    pid: int,
    *,
    kind: str,
    lifetime: str,
    owner: str,
    owner_pid: int = 0,
    item: str = "",
    unit: str = "",
    group: bool = False,
    cwd: str = "",
    epoch: int = 0,
) -> M.Entry:
    """Record that ddflow started process ``pid``. The boot id, start time, argv and group come
    from the kernel; ``owner_pid``'s start time too, so the owner is judged as a process life.
    Refused when the process is not there (nothing to identify) or the words are not known."""
    if lifetime not in M.LIFETIMES:
        raise LedgerError(f"unknown lifetime {lifetime!r}: one of {', '.join(M.LIFETIMES)}")
    if not kind.strip():
        raise LedgerError("a ledger entry names what started it (kind): lane, gate, ci, companion")
    state = table.inspect(pid)
    if state is None:
        raise LedgerError(f"process {pid} is not running: nothing to identify, nothing recorded")
    boot = table.boot_id()
    owner_start = ""
    if owner_pid > 0:
        seen = table.inspect(owner_pid)
        owner_start = seen.start if seen else ""
        if not owner_start:
            owner_pid = 0  # an owner already gone cannot be watched: record none
    eid = M.identity(boot, state.pid, state.start)
    log.append(
        STARTED,
        eid,
        {
            "boot_id": boot,
            "pid": state.pid,
            "start": state.start,
            "argv": list(clip_argv(state.argv)),
            "argv_digest": argv_digest(state.argv),
            "pgid": state.pgid,
            "group": bool(group),
            "cwd": cwd,
            "kind": kind,
            "lifetime": lifetime,
            "owner": owner,
            "owner_pid": owner_pid,
            "owner_start": owner_start,
            "item": item,
            "unit": unit,
            "epoch": int(epoch),
        },
    )
    return M.Entry(
        eid, boot, state.pid, state.start, clip_argv(state.argv), argv_digest(state.argv), state.pgid, bool(group),
        cwd, kind, lifetime, owner, owner_pid, owner_start, item, unit, int(epoch), 0.0,
    )  # fmt: skip


def record_ended(log: Appender, entry_id: str, *, reason: str) -> None:
    """Record that the process ended by itself (or is known gone): the ledger stops watching it."""
    log.append(ENDED, entry_id, {"reason": reason[: BOUNDS.reason_chars]})


def _from_started(ev: Event) -> M.Entry:
    d, at = ev.data, CK.epoch(ev.ts)
    argv = d.get("argv")
    return M.Entry(
        id=ev.subject,
        boot_id=_str(d, "boot_id"),
        pid=_int(d, "pid"),
        start=_str(d, "start"),
        argv=tuple(a for a in argv if isinstance(a, str)) if isinstance(argv, list) else (),
        argv_digest=_str(d, "argv_digest"),
        pgid=_int(d, "pgid"),
        group=bool(d.get("group")),
        cwd=_str(d, "cwd"),
        kind=_str(d, "kind"),
        lifetime=_str(d, "lifetime") or M.EPHEMERAL,
        owner=_str(d, "owner"),
        owner_pid=_int(d, "owner_pid"),
        owner_start=_str(d, "owner_start"),
        item=_str(d, "item"),
        unit=_str(d, "unit"),
        epoch=_int(d, "epoch"),
        started_at=at,
    )


def entries(events: Iterable[Event] | Sequence[Event]) -> dict[str, M.Entry]:
    """Every process the log says ddflow started, by ledger id. An end or a reap of a process
    that never started says nothing about one. A second start of one identity changes nothing."""
    out: dict[str, M.Entry] = {}
    for ev in events:
        if ev.kind == STARTED:
            out.setdefault(ev.subject, _from_started(ev))
            continue
        cur = out.get(ev.subject)
        if cur is None or ev.kind not in (ENDED, REAPED):
            continue
        at = CK.epoch(ev.ts)
        why = _str(ev.data, "reason") or _str(ev.data, "result")
        state = M.REAPED if ev.kind == REAPED else M.ENDED
        if cur.state == M.RUNNING or state == M.REAPED:
            out[ev.subject] = _ended(cur, state, why, at)
    return out


def _ended(cur: M.Entry, state: str, why: str, at: float) -> M.Entry:
    return replace(cur, state=state, reason=why, ended_at=at)


def descends(table: ProcControl, pid: int, anchors: set[int]) -> bool:
    """Whether ``pid`` is a descendant (not the same process) of one of ``anchors``."""
    seen: set[int] = set()
    cur = table.inspect(pid)
    for _ in range(BOUNDS.hops):
        if cur is None or cur.ppid <= 1 or cur.ppid in seen:
            return False
        if cur.ppid in anchors:
            return True
        seen.add(cur.ppid)
        cur = table.inspect(cur.ppid)
    return False


def register(
    log: Appender, table: ProcControl, pid: int, *, owner_pid: int = 0, **fields: Any
) -> M.Entry:
    """`record_started` for a process a caller says it started. The ledger is what the reaper
    may stop, so a claim must be one the caller can stand behind: ``pid`` has to be a
    DESCENDANT of this process or of its parent (the shell or agent that ran the command);
    ``owner_pid`` only names who is watched, it vouches for nothing. Another user's or an
    unrelated process is refused, never recorded."""
    me = table.inspect(table.own_pid())
    anchors = {table.own_pid(), me.ppid if me else 0} - {0, 1}
    if pid in (table.own_pid(), 1) or not descends(table, pid, anchors):
        raise LedgerError(
            f"process {pid} is not a descendant of this process or its parent: "
            "ddflow records only processes the caller started"
        )
    return record_started(log, table, pid, owner_pid=owner_pid, **fields)
