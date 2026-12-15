"""The controller registry: who the control sessions of one clone are (CM-ctl-kinds).

A *controller* is a control session: what a person or a harness runs, and what launches and
owns lanes. It has an id ddflow mints from what BINDS it, in this order: the harness's own
session id, a declared name (`DDFLOW_COORDINATOR`), else an MCP connection. The id is derived
from the clone and that binding and from nothing that changes with a restart or a compaction,
so the same session keeps it, and two processes registering at once mint one id.

The registry is a pure function of the `controller.*` events (`registry`). The writers
(`register`, `beat`, `end`) decide under the log's append lock. Nothing here
reads the environment or a process: the caller passes the `procowner.Instance` it observed.
A record keeps the harness, the clone and the host, so "my own controller on this machine"
can be asked of it later.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..adapters.digest import content_digest
from ..core import clock as CK
from ..core import provenance as PV
from ..core.events import Event
from ..infra import procowner as PO
from .logview import log_view_of, view_events

#: The default bounds of a record: the lanes it names (the newest are kept) and the longest
#: authored reason. A caller may pass others.
LANES_KEPT = 16
REASON_CHARS = 300

STARTED = "controller.started"
HEARTBEAT = "controller.heartbeat"
ENDED = "controller.ended"
HANDED_OFF = "controller.handed_off"


class RegistryError(ValueError):
    """A request the registry cannot honour; the message says why."""


#: Set around a command (`api/controllers.beating`): records the caller's controller now. What
#: appends something a watcher attributes by controller calls it first.
ANNOUNCE: contextvars.ContextVar[Callable[[], object] | None] = contextvars.ContextVar(
    "ddflow_controller_announce", default=None
)

#: The role of a person's own agent session, which answers its own approvals.
USER = "user"


@dataclass(frozen=True)
class Binding:
    """What a call knows about the control session making it."""

    source: str  # "harness" | "declared" | "mcp"
    ref: str  # the session id, declared name or connection id
    clone: str
    harness: str
    lane: str
    role: str = "control"
    boot_id: str = ""
    pidns: str = ""
    host: str = ""
    pid: int = 0
    start: str = ""


@dataclass(frozen=True)
class Controller:
    """One controller as the log has it."""

    id: str
    source: str
    ref: str
    clone: str
    harness: str
    role: str
    state: str  # "running" | "ended" | "handed_off"
    lanes: tuple[str, ...]
    boot_id: str
    pidns: str
    host: str
    pid: int
    start: str
    started_at: float
    seen_at: float
    successor: str = ""
    reason: str = ""


def bind(
    instance: PO.Instance | None,
    *,
    clone: str,
    harness: str,
    lane: str,
    connection: str = "",
    role: str = "control",
) -> Binding | None:
    """The binding of a call: the observed session (discovered or declared), else the MCP
    ``connection`` it came over, else None -- a call ddflow cannot tie to a session."""
    common: dict[str, Any] = {"clone": clone, "harness": harness, "lane": lane, "role": role}
    if instance is not None and instance.session:
        source = "declared" if isinstance(instance, PO.DeclaredParent) else "harness"
        return Binding(
            source,
            instance.session,
            boot_id=instance.boot_id,
            pidns=instance.pidns,
            host=instance.host,
            pid=instance.pid,
            start=instance.start,
            **common,
        )
    return Binding("mcp", connection, **common) if connection else None


def controller_id(b: Binding) -> str:
    """The id ``b`` mints: the clone and what binds it, never the process."""
    return "C-" + content_digest("\0".join((b.clone, b.source, b.ref)), errors="surrogatepass")[:12]


def _str(d: dict[str, Any], key: str, was: str = "") -> str:
    value = d.get(key)
    return value if isinstance(value, str) and value else was


def _moved(c: Controller, boot: str, host: str) -> bool:
    """Whether an observed boot or host says another machine life than the record's. Two known
    boot ids decide alone (a host can be renamed); otherwise the host name does."""
    if boot and c.boot_id:
        return boot != c.boot_id
    return bool(host and c.host and host != c.host)


def _other_process(c: Controller, pidns: str, pid: int) -> bool:
    """Whether an observed namespace or pid says another process. A declared session's pid is
    its launcher's, which changes with every call and says nothing."""
    if pidns and c.pidns and pidns != c.pidns:
        return True
    return c.source == "harness" and bool(pid and c.pid and pid != c.pid)


def _pid(d: dict[str, Any]) -> int:
    """The observed pid; 0 when none was."""
    pid = d.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else 0


def _kept(seen: str, was: str, forget: bool) -> str:
    """The observed value, or the recorded one unless it belongs to what is now gone."""
    return seen or ("" if forget else was)


def _process(d: dict[str, Any], c: Controller) -> dict[str, Any]:
    """The process facts after ``d``: what it did not observe stays as it was, unless ``d``
    shows another process, of which the old facts are not."""
    boot, pidns, host = _str(d, "boot_id"), _str(d, "pidns"), _str(d, "host")
    pid, start = _pid(d), _str(d, "start")
    elsewhere = _moved(c, boot, host)
    unpaired = bool(not pid and c.pid and start and start != c.start)  # a start of no known pid
    other = elsewhere or unpaired or _other_process(c, pidns, pid)
    repid = bool(pid and c.pid and pid != c.pid)
    return {
        "boot_id": _kept(boot, c.boot_id, elsewhere),
        "pidns": _kept(pidns, c.pidns, elsewhere),
        "host": _kept(host, c.host, elsewhere),
        "pid": pid or (0 if other else c.pid),
        # A start time is one pid's: another pid never inherits it, whoever's session it is.
        "start": _kept(start, c.start, other or repid),
    }


def _seen(c: Controller, d: dict[str, Any], at: float, lanes_kept: int) -> Controller:
    lane = _str(d, "lane")
    lanes = c.lanes
    if lane and lane not in lanes:
        lanes = (*lanes, lane)[-max(1, lanes_kept) :]
    harness = c.harness or _str(d, "harness")  # detected on a later call than the first
    return replace(c, harness=harness, lanes=lanes, seen_at=max(c.seen_at, at), **_process(d, c))


def _step(c: Controller | None, ev: Event, lanes_kept: int) -> Controller | None:
    d, at = ev.data, CK.epoch(ev.ts)
    if ev.kind == STARTED:
        base = c or Controller(
            id=ev.subject,
            source=_str(d, "source"),
            ref=_str(d, "ref"),
            clone=_str(d, "clone"),
            harness=_str(d, "harness"),
            role=_str(d, "role", "control"),
            state="running",
            lanes=(),
            boot_id="",
            pidns="",
            host="",
            pid=0,
            start="",
            started_at=at,
            seen_at=at,
        )
        return replace(_seen(base, d, at, lanes_kept), state="running", successor="", reason="")
    if c is None:  # a record of a controller that never started says nothing about one
        return None
    if ev.kind == HEARTBEAT:
        return _seen(c, d, at, lanes_kept)
    if ev.kind == ENDED:
        return replace(c, state="ended", reason=_str(d, "reason"), seen_at=max(c.seen_at, at))
    return replace(
        c,
        state="handed_off",
        successor=_str(d, "to"),
        reason=_str(d, "reason"),
        seen_at=max(c.seen_at, at),
    )


def registry(events: Sequence[Event], *, lanes_kept: int = LANES_KEPT) -> dict[str, Controller]:
    """Every controller the log knows, by id."""
    out: dict[str, Controller] = {}
    for ev in events:
        if ev.kind in (STARTED, HEARTBEAT, ENDED, HANDED_OFF):
            got = _step(out.get(ev.subject), ev, lanes_kept)
            if got is not None:
                out[ev.subject] = got
    return out


def _wrote_as(known: Mapping[str, Controller], lane: str) -> list[Controller]:
    """The running controllers that wrote as ``lane``, newest sign of life first."""
    name = PV.clean(lane)
    got = [c for c in known.values() if c.state == "running" and name in c.lanes]
    return sorted(got, key=lambda c: c.seen_at, reverse=True)


def whose(known: Mapping[str, Controller], lane: str, mine: str) -> str:
    """Whose agent ``lane`` is, for a message to the caller (controller ``mine``); "" when no
    controller on record wrote as it. An agent name two controllers used is the newest one's."""
    got = _wrote_as(known, lane)
    if not got:
        return ""
    c = got[0]
    if c.id == mine:
        return f"an agent of your own session (controller {mine})"
    if c.role == USER:
        return f"a user-run session's agent (controller {c.id}): its user decides when it lets go"
    # a launched lane is recorded as 'control' today (CM-ctl-worker-role): name no kind
    return f"an agent of another session (controller {c.id}, role {c.role})"


def keeps_asks(
    known: Mapping[str, Controller], lane: str, mine: str, *, now: float, quiet_s: float
) -> Controller | None:
    """The user-run session that keeps ``lane``'s approvals and questions to itself: the newest
    writer of that name, not the caller (``mine``), and seen within ``quiet_s`` (0: none keeps
    any). A sign of life ahead of the clock proves nothing."""
    got = _wrote_as(known, lane)
    if quiet_s <= 0 or not got:
        return None
    c = got[0]
    keeps = c.id != mine and c.role == USER and 0 <= now - c.seen_at <= quiet_s
    return c if keeps else None


def _facts(b: Binding, via: str) -> dict[str, Any]:
    return {
        "lane": PV.clean(b.lane),
        "harness": PV.clean(b.harness),
        "boot_id": PV.clean(b.boot_id),
        "pidns": PV.clean(b.pidns),
        "host": PV.clean(b.host),
        "pid": b.pid,
        "start": PV.clean(b.start),
        "via": PV.clean(via),
    }


def _news(c: Controller, b: Binding, lanes_kept: int) -> bool:
    """Whether ``b`` observed something the record does not have: another process life, or a new
    lane. What a call did not observe is never news. A declared session's pid is whatever process
    launched this call, another one each time, so for it only another boot or host is another
    life. A record full of lanes takes a new one only with a due heartbeat: more lanes than it
    holds must not make every call news."""
    seen: list[tuple[object, object]] = [
        (PV.clean(b.boot_id), c.boot_id),
        (PV.clean(b.host), c.host),
    ]
    if b.source == "harness":
        seen += [(PV.clean(b.pidns), c.pidns), (b.pid, c.pid), (PV.clean(b.start), c.start)]
    lane = PV.clean(b.lane)
    fresh = bool(lane and lane not in c.lanes and len(c.lanes) < lanes_kept)
    fresh = fresh or bool(PV.clean(b.harness) and not c.harness)
    return fresh or any(now and now != was for now, was in seen)


def _write(
    log: Any, b: Binding, via: str, fresh: tuple[float, float] | None, lanes_kept: int
) -> Controller:
    """Register ``b``, or beat for it when it has news or its last sign of life is outside the
    ``fresh`` window (older, or ahead of a clock since stepped back; None: only registration
    and news)."""
    cid = controller_id(b)
    with (
        log_view_of(log),
        log.decide_then_append(
            lambda: registry(view_events(log), lanes_kept=lanes_kept).get(cid)
        ) as cur,
    ):
        if cur is not None and cur.state == "handed_off":
            return cur  # the rotated-out session is not revived
        if cur is None or cur.state == "ended":
            data = {
                **_facts(b, via),
                "source": b.source,
                "ref": PV.clean(b.ref),
                "clone": PV.clean(b.clone),
                "role": PV.clean(b.role),
            }
            ev = log.append(STARTED, cid, data)
        elif _news(cur, b, lanes_kept) or (fresh and not fresh[0] < cur.seen_at <= fresh[1]):
            ev = log.append(HEARTBEAT, cid, _facts(b, via))
        else:
            return cur
        got = _step(cur, ev, lanes_kept)
        assert got is not None  # STARTED always yields one, and HEARTBEAT had ``cur``
        return got


def register(log: Any, b: Binding, *, via: str, lanes_kept: int = LANES_KEPT) -> Controller:
    """The controller of ``b``, registered if the log does not have it running."""
    return _write(log, b, via, None, lanes_kept)


def beat(
    log: Any,
    b: Binding,
    *,
    every_s: float,
    via: str,
    clock: Clock = CLOCK,
    lanes_kept: int = LANES_KEPT,
) -> Controller:
    """A sign of life of ``b``: written at most once in ``every_s`` seconds, at once when its
    process or lane is new, and as a registration when the controller is not running."""
    now = clock.wall()
    return _write(log, b, via, (now - every_s, now + every_s), lanes_kept)


def _running(log: Any, cid: str, lanes_kept: int) -> Controller | None:
    got = registry(view_events(log), lanes_kept=lanes_kept).get(cid)
    if got is None:
        raise RegistryError(f"no controller {PV.clean(cid)} on record")
    return got if got.state == "running" else None


def end(
    log: Any,
    cid: str,
    *,
    reason: str = "",
    reason_chars: int = REASON_CHARS,
    lanes_kept: int = LANES_KEPT,
) -> Controller | None:
    """Record that ``cid`` is over; None when it already was (ended or handed off)."""
    with log_view_of(log), log.decide_then_append(lambda: _running(log, cid, lanes_kept)) as cur:
        if cur is None:
            return None
        data = {"reason": PV.clean(reason, cap=reason_chars)}
        return _step(cur, log.append(ENDED, cid, data), lanes_kept)


def _successor(log: Any, cid: str, to: str, lanes_kept: int) -> Controller | None:
    """``cid``'s record while it can still hand off to ``to``; None when ``cid`` is over."""
    mine = _running(log, cid, lanes_kept)
    if mine is None:  # a repeated hand-off is a no-op, whatever became of the successor
        return None
    nxt = registry(view_events(log), lanes_kept=lanes_kept).get(to)
    if to == cid or nxt is None or nxt.state != "running":
        raise RegistryError(f"no other running controller {PV.clean(to)!r} to hand off to")
    return mine


def hand_off(
    log: Any,
    cid: str,
    to: str,
    *,
    reason: str = "",
    reason_chars: int = REASON_CHARS,
    lanes_kept: int = LANES_KEPT,
) -> Controller | None:
    """Record that ``cid`` passed its role to the running controller ``to``; None when ``cid``
    was already over. A handed-off controller is never revived."""
    with (
        log_view_of(log),
        log.decide_then_append(lambda: _successor(log, cid, to, lanes_kept)) as cur,
    ):
        if cur is None:
            return None
        data = {"to": to, "reason": PV.clean(reason, cap=reason_chars)}
        return _step(cur, log.append(HANDED_OFF, cid, data), lanes_kept)


def user_run(known: Mapping[str, Controller], lane: str, mine: str) -> Controller | None:
    """The running user-run session (role ``user``) other than ``mine`` whose agent ``lane``
    is, or None. What `whose` words as "a user-run session's agent": a person decides when it
    lets go, so nobody else's recovery takes it."""
    for c in _wrote_as(known, lane):
        if c.id != mine and c.role == USER:
            return c
    return None
