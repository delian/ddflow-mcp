"""A lane's named control-session owner, its epoch, orphan detection and adoption (RS-owner-epoch).

After a restart every harness subagent is gone, but the log still says who launched each lane.
The owner of a lane is the control session whose command claimed it (subagents share their
parent's session). One event kind, ``lane.owned``, records an owner at an EPOCH:

* ``record_claim`` (``ddflow claim``): the first owner is epoch 1; another owner instance
  claiming the lane takes the next epoch. The same instance again writes nothing when asked
  plainly (a heartbeat's first-owner record); a GRANTED claim asks ``dated=True`` and appends
  the record again at the same epoch, under the lease's own lock hold, so the owner record is
  never older than the lease it was made with (``not_the_claimer``, Bd7bb244b65).
* ``adopt`` (``ddflow lanes adopt``): a compare-and-swap on the epoch, decided under the log's
  append lock (``decide_then_append``), so of two controllers that read the same epoch only one
  writes epoch+1 and the other is told the epoch moved. It takes a lane whose owner is
  DECIDABLY dead (boot id, pid and start time: no heartbeat to wait out); an owner that cannot
  be checked from here (another host or pid namespace), or a live one that is silent past the ttl
  (a stalled owner), only once its heartbeat is stale AND the caller names its epoch; any other
  live owner never. Nothing is signalled: `adopt` never stops a
  process, a stalled owner is fenced.
* ``fenced``: a write by a control session that owned the lane at an OLDER epoch is refused
  (Kleppmann's fencing: a paused old owner must not act after a takeover). A stranger that never
  owned the lane is not fenced; and a session that is the current owner by id is not fenced by
  its own older record.
* ``view`` / ``orphans``: mine, peers and orphans for ``ddflow lanes owners`` and the session
  start that resumes lanes (RS-session-start-resume): a bounded list, no side effects.

The harness session id, boot id, pid and start time come from ``infra.procowner``. The epoch
lives only in these events; the folded state carries nothing (``core/handlers/lane.py``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.env import DEFAULT as ENV
from ...config import Config
from ...core import clock as CK
from ...core import provenance as PV
from ...core.events import Event
from ...infra import procowner as PO
from .. import controllers as CT
from .. import harnessreg as HR
from .. import sessions as S
from ..logview import log_view_of, view_events
from . import owner_scope as OS

KIND = "lane.owned"
_COORDINATOR_ENV = "DDFLOW_COORDINATOR"
#: Why a row is in each class, worst first: the order the view lists them in.
CLASSES = ("orphan", "unowned", "mine", "peer")
#: Items a row names (the rest are counted): rows stay short whatever a lane holds.
_ITEMS_SHOWN = 3


@dataclass(frozen=True)
class Owned:
    """One ``lane.owned`` record."""

    lane: str
    epoch: int
    via: str
    session: str
    boot_id: str
    pidns: str
    host: str
    pid: int
    start: str
    prev_epoch: int
    prev_session: str
    at: float
    event: str
    launch_parent: bool = False
    launch_parent_pidns: str = ""
    harness: str = ""  #: the coding agent, "" when not on record
    clone: str = ""
    controller: str = ""  #: the controller registry's id for this session, "" when it is off

    @property
    def instance(self) -> PO.Instance:
        return PO.Instance(self.session, self.boot_id, self.pidns, self.host, self.pid, self.start)


@dataclass(frozen=True)
class Adopted:
    """The answer of `adopt`: whether this caller now owns the lane, and why not otherwise."""

    ok: bool
    why: str
    owned: Owned | None


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _owned(e: Event) -> Owned:
    d = e.data
    return Owned(
        lane=str(d.get("lane") or e.subject),
        epoch=_int(d.get("epoch")),
        via=str(d.get("via") or ""),
        session=str(d.get("session") or ""),
        boot_id=str(d.get("boot_id") or ""),
        pidns=str(d.get("pidns") or ""),
        host=str(d.get("host") or ""),
        pid=_int(d.get("pid")),
        start=str(d.get("start") or ""),
        prev_epoch=_int(d.get("prev_epoch")),
        prev_session=str(d.get("prev_session") or ""),
        at=CK.epoch(e.ts),
        event=e.id,
        launch_parent=d.get("launch_parent") is True,
        launch_parent_pidns=str(d.get("launch_parent_pidns") or ""),
        harness=str(d.get("harness") or ""),
        clone=str(d.get("clone") or ""),
        controller=str(d.get("controller") or ""),
    )


def history(events: Sequence[Event]) -> dict[str, list[Owned]]:
    """Every owner record per lane, oldest first (the log's order)."""
    out: dict[str, list[Owned]] = {}
    for e in events:
        if e.kind == KIND:
            rec = _owned(e)
            out.setdefault(rec.lane, []).append(rec)
    return out


def latest(events: Sequence[Event]) -> dict[str, Owned]:
    """The current owner per lane: the highest epoch, the later record on a tie (a refresh)."""
    return {lane: _last_of_top(recs) for lane, recs in history(events).items()}


def _last_of_top(recs: list[Owned]) -> Owned:
    top = max(r.epoch for r in recs)
    return [r for r in recs if r.epoch == top][-1]


def current_instance(cfg: Config) -> PO.Instance | None:
    """Resolve the harness session or bind a declared coordinator to the launch parent."""
    own = cfg.lane_owner.sessions_dir
    environ = ENV.snapshot()
    discovered = PO.current(
        (own,) if own else HR.session_dirs(),
        HR.session_pid_vars(),
        HR.session_env_vars(),
        environ,
    )
    declared = PO.declared_parent(PV.clean(environ.get(_COORDINATOR_ENV, "")))
    if discovered is None:
        return declared
    if declared is not None and discovered.key == declared.key:
        # Discovery may become available after the same process used the declaration.
        return replace(discovered, session=declared.session)
    return discovered


def _same(rec: Owned, here: PO.Instance) -> bool:
    """Use named sessions when available and process life for older unnamed records."""
    if rec.session and here.session:
        return rec.session == here.session
    return rec.instance.key == here.key


def _same_process(rec: Owned, here: PO.Instance) -> bool:
    """Compare process evidence across native and declared discovery transitions."""
    instance = rec.instance
    if rec.launch_parent:
        instance = replace(instance, pidns=rec.launch_parent_pidns)
    return instance.key == here.key


def _data(lane: str, here: PO.Instance, epoch: int, via: str, prev: Owned | None) -> dict[str, Any]:
    launch_parent = isinstance(here, PO.DeclaredParent)
    return {
        "lane": lane,
        "epoch": epoch,
        "via": via,
        "session": PV.clean(here.session),
        "boot_id": PV.clean(here.boot_id),
        # Older readers compare namespaces before deciding process liveness.
        "pidns": "" if launch_parent else PV.clean(here.pidns),
        "host": PV.clean(here.host),
        "pid": here.pid,
        "start": PV.clean(here.start),
        "prev_epoch": prev.epoch if prev else 0,
        "prev_session": PV.clean(prev.session) if prev else "",
        **(
            {"launch_parent": True, "launch_parent_pidns": PV.clean(here.pidns)}
            if launch_parent
            else {}
        ),
    }


def _controller(cfg: Config, here: PO.Instance, clone: str, harness: str, lane: str) -> str:
    """The id `services.controllers` mints for this session, so the two records name one."""
    if not cfg.controllers.record:
        return ""
    bound = CT.bind(here, clone=clone, harness=harness, lane=lane)
    return CT.controller_id(bound) if bound else ""


def _write(
    log: Any,
    lane: str,
    here: PO.Instance,
    via: str,
    cur: Owned | None,
    refresh: bool = False,
    *,
    cfg: Config,
) -> Owned | None:
    """Append the owner record that follows ``cur`` for ``here``, or None when ``here`` already
    is that owner process (nothing to say). The same SESSION in a new process life only
    refreshes the instance at the same epoch: the owner did not change. ``refresh`` writes that
    same-epoch record for the same process too: a granted claim dates its owner record, so
    the record is never older than the lease it was made with (`not_the_claimer`)."""
    observed = here  # what binds the controller id, before an older record stands in for it
    if (
        cur is not None
        and not cur.launch_parent
        and isinstance(here, PO.DeclaredParent)
        and cur.session == here.session
        and _same_process(cur, here)
    ):
        # Bd11bad4fe7: verified process identity outranks a temporarily absent harness file.
        here = cur.instance
    if cur is not None and _same_process(cur, here) and cur.session == here.session and not refresh:
        return None
    if cur is not None and _same(cur, here):
        epoch = cur.epoch
    else:
        epoch = (cur.epoch if cur else 0) + 1
    harness = OS.harness_of(here, ENV.snapshot())
    if not harness and cur is not None and _same_process(cur, here):
        harness = cur.harness
    data = _data(lane, here, epoch, via, cur)
    clone = log.clone_id()
    data |= {
        "harness": PV.clean(harness),
        "clone": PV.clean(clone),
        "controller": _controller(cfg, observed, clone, harness, lane),
    }
    ev = log.append(KIND, lane, data)
    return _owned(ev)


def record_claim(
    log: Any,
    cfg: Config,
    lane: str,
    here: PO.Instance | None,
    *,
    first_only: bool = False,
    dated: bool = False,
) -> Owned | None:
    """The owner record a claim by ``lane`` under ``here`` writes, or None (no known session,
    the knob is off, or this instance already owns the lane). ``first_only`` (a heartbeat) writes
    only for a lane that has no owner yet, so a lane claimed before owners were recorded gets
    one at its next heartbeat and a heartbeat never takes an owned lane over.    ``dated`` (the grant hook of a
    claim): the same owner process writes its record again at the same epoch, so the record is
    as new as the lease it was made with (`not_the_claimer` reads a record older than a lease
    as not that claim's)."""
    if here is None or not lane or not cfg.lane_owner.record_on_claim:
        return None
    with (
        log_view_of(log),
        log.decide_then_append(lambda: latest(view_events(log)).get(lane)) as cur,
    ):
        if first_only and cur is not None:
            return None
        return _write(
            log, lane, here, "heartbeat" if first_only else "claim", cur, refresh=dated, cfg=cfg
        )


def beat(st: Any, owner: Owned, lane: str) -> float:
    """The newest sign of life of the lane's owner: the owner record itself or a renewal of a
    lease the lane holds. The owner's own process is never polled."""
    best = owner.at
    items = getattr(st, "items", None) or {}
    for it in items.values():
        ls = getattr(it, "lease", None)
        if ls is not None and ls.holder == lane:
            best = max(best, float(ls.renewed_at))
    return best


def _judge(
    cfg: Config, st: Any, rec: Owned, here: PO.Instance | None, now: float
) -> tuple[str, bool, str]:
    """(class, decided, why) of the lane whose owner is ``rec``, seen from ``here``."""
    if here is not None and _same(rec, here):
        return "mine", True, "this control session owns it"
    if rec.launch_parent:
        return "peer", False, f"owner {PV.clean(rec.session)} has launch parent evidence only"
    state, why = PO.verdict(rec.instance, here)
    if state == "dead":
        return "orphan", True, f"owner session {PV.clean(rec.session) or '?'}: {why}"
    if state == "alive":
        return "peer", True, f"owner session {PV.clean(rec.session) or '?'}: {why}"
    age = now - beat(st, rec, rec.lane)
    ttl = int(cfg.lane_owner.ttl_s)
    if ttl > 0 and age > ttl:
        return "orphan", False, f"no heartbeat for {int(age)}s (ttl {ttl}s) and {why}"
    return "peer", False, f"{why}; heartbeat {int(age)}s ago"


def _holds(st: Any) -> dict[str, list[str]]:
    """The unfinished items each lane holds a lease on (live or lapsed), by lane."""
    out: dict[str, list[str]] = {}
    for iid, it in sorted((getattr(st, "items", None) or {}).items()):
        ls = getattr(it, "lease", None)
        if ls is not None and not it.terminal and not getattr(it, "removed", False):
            out.setdefault(ls.holder, []).append(iid)
    return out


def unowned_notes(events: Sequence[Event], st: Any, cfg: Config) -> list[str]:
    """Name unfinished lanes with no owner, regardless of the owner-recording write knob."""
    lanes = sorted(_holds(st).keys() - latest(events).keys())
    cap = int(cfg.lanes.fleet_max_rows)
    shown = lanes[:cap] if cap > 0 else lanes
    notes = [
        f"lane {PV.clean(lane)} has unfinished leases and no owner on record. "
        f"Set {_COORDINATOR_ENV} before launch when the harness has no session discovery."
        for lane in shown
    ]
    if len(shown) < len(lanes):
        notes.append(
            f"{len(lanes) - len(shown)} more unowned lanes. Run `ddflow lanes owners --all`."
        )
    return notes


def view(
    events: Sequence[Event],
    st: Any,
    cfg: Config,
    now: float,
    here: PO.Instance | None,
    *,
    show_all: bool = False,
) -> dict[str, Any]:
    """Mine, peers, orphans and unowned lanes: ``{"rows", "more", "counts", "me"}``.

    Orphans first. With a folded state ``st`` a lane whose owner is dead but which holds no
    unfinished lease is not an orphan, just a finished lane (listed only with ``show_all``).
    Cut at ``[lanes] fleet_max_rows`` with the count of what was left out."""
    owners = latest(events)
    held = _holds(st) if st is not None else {}
    rows: list[dict[str, Any]] = []
    for lane, rec in owners.items():
        cls, decided, why = _judge(cfg, st, rec, here, now)
        items = held.get(lane, [])
        if st is not None and cls == "orphan" and not items and not show_all:
            continue
        rows.append(_row(lane, cls, decided, why, rec, items, now, st))
    if st is not None:
        for lane, items in sorted(held.items()):
            if lane not in owners:
                rows.append(_unowned(lane, items))
    rows.sort(key=lambda r: (CLASSES.index(r["class"]), r["lane"]))
    cap = int(cfg.lanes.fleet_max_rows)
    shown = rows if show_all or cap <= 0 else rows[:cap]
    counts = {c: sum(1 for r in rows if r["class"] == c) for c in CLASSES}
    return {
        "rows": shown,
        "more": len(rows) - len(shown),
        "counts": counts,
        "me": _me(here),
    }


def _me(here: PO.Instance | None) -> dict[str, Any]:
    if here is None:
        return {"session": "", "pid": 0}
    return {"session": PV.clean(here.session), "pid": here.pid}


def _row(lane, cls, decided, why, rec: Owned, items, now, st) -> dict[str, Any]:
    row = {
        "lane": PV.clean(lane),
        "class": cls,
        "decided": decided,
        "why": why,
        "epoch": rec.epoch,
        "session": PV.clean(rec.session),
        "pid": rec.pid,
        "via": rec.via,
        "since": rec.at,
        "heartbeat_age_s": int(max(0.0, now - beat(st, rec, lane))),
        "items": items[:_ITEMS_SHOWN],
        "items_total": len(items),
    }
    if cls == "orphan":
        row["adopt"] = f"ddflow lanes adopt {PV.clean(lane)} --epoch {rec.epoch}"
    return row


def _unowned(lane: str, items: list[str]) -> dict[str, Any]:
    return {
        "lane": PV.clean(lane),
        "class": "unowned",
        "decided": False,
        "why": "no owner on record",
        "epoch": 0,
        "session": "",
        "pid": 0,
        "via": "",
        "since": 0.0,
        "heartbeat_age_s": 0,
        "items": items[:_ITEMS_SHOWN],
        "items_total": len(items),
    }


def orphans(
    events: Sequence[Event], st: Any, cfg: Config, now: float, here: PO.Instance | None
) -> list[dict[str, Any]]:
    """The lanes a new control session may adopt: ``[{lane, epoch, why, session, items}]``, at
    most ``[lanes] fleet_max_rows``. The small read a session start builds on."""
    got = view(events, st, cfg, now, here)
    return [
        {k: r[k] for k in ("lane", "epoch", "why", "session", "items", "decided")}
        for r in got["rows"]
        if r["class"] == "orphan"
    ]


def render(data: dict[str, Any]) -> str:
    """The plain-text owners table."""
    me = data["me"]
    head = f"control session {me['session'] or '(none: this command runs under no known session)'}"
    counts = ", ".join(f"{n} {c}" for c, n in data["counts"].items() if n)
    lines = [f"{head}; lanes: {counts or 'none'}"]
    for r in data["rows"]:
        left = f"  {r['lane']:<24} {r['class']:<8} epoch {r['epoch']:<3}"
        held = ",".join(r["items"]) + (
            f" +{r['items_total'] - len(r['items'])}" if r["items_total"] > len(r["items"]) else ""
        )
        lines.append(f"{left} {held or '-'}  {r['why']}")
        if r.get("adopt"):
            lines.append(f"      -> {r['adopt']}")
    if data["more"]:
        lines.append(f"  ... {data['more']} more (--all)")
    return "\n".join(lines)


# --- adoption --------------------------------------------------------------------------


def _refusal(
    cfg: Config,
    st: Any,
    lane: str,
    cur: Owned | None,
    here: PO.Instance,
    epoch: int | None,
    live_lease: bool,
    now: float,
) -> str:
    """Why ``here`` may not take ``lane`` as it stands ('' when it may)."""
    if cur is None:
        return _refusal_unowned(lane, epoch, live_lease)
    if epoch is not None and epoch != cur.epoch:
        return (
            f"lost the compare-and-swap: lane {lane}'s epoch is now {cur.epoch} (owner session "
            f"{PV.clean(cur.session) or '?'}), not {epoch}; run `ddflow lanes owners` again"
        )
    if _same(cur, here):
        return ""
    if cur.launch_parent:
        return (
            f"lane {lane} has only launch parent evidence for {PV.clean(cur.session)}. "
            "Contact that coordinator or ask the operator to resolve ownership."
        )
    cls, decided, why = _judge(cfg, st, cur, here, now)
    stalled = cfg.lane_owner.ttl_s > 0 and now - beat(st, cur, lane) > cfg.lane_owner.ttl_s
    if cls == "peer" and decided:
        return _refusal_alive(cfg, lane, cur, epoch, stalled, why)
    if cls == "peer":
        return (
            f"lane {lane}'s owner cannot be checked from here and its heartbeat is fresh ({why}); "
            "wait, or ask it to let go"
        )
    if not decided and epoch != cur.epoch:
        return (
            f"lane {lane}'s owner cannot be checked from here ({why}); to take it anyway pass "
            f"epoch={cur.epoch}, the epoch you saw in `ddflow lanes owners`"
        )
    return ""


def _refusal_unowned(lane: str, epoch: int | None, live_lease: bool) -> str:
    """A lane with no owner on record: any epoch but 0 lost the swap; a live lease needs epoch 0."""
    if epoch not in (None, 0):
        return (
            f"lost the compare-and-swap: lane {lane} has no owner yet (epoch 0), not {epoch}; "
            "run `ddflow lanes owners` again"
        )
    if live_lease and epoch != 0:
        return (
            f"lane {lane} has no owner on record but holds a live lease: it may be running "
            "under a control session that predates owners; pass epoch=0 to take it deliberately"
        )
    return ""


def _refusal_alive(
    cfg: Config, lane: str, cur: Owned, epoch: int | None, stalled: bool, why: str
) -> str:
    """A live owner is not taken, unless it is silent past the ttl and the caller named its epoch
    (fenced by the new epoch, never signalled)."""
    if stalled and epoch == cur.epoch:
        return ""
    text = (
        f"lane {lane}'s owner is alive ({why}): it is not an orphan, and ddflow never stops a "
        "process it did not start"
    )
    if stalled:
        text += (
            f"; it shows no sign of life for {cfg.lane_owner.ttl_s}s: pass epoch={cur.epoch} to "
            "take it, fenced"
        )
    return text


def _handoff(log: Any, lane: str, here: PO.Instance, cur: Owned | None, new: Owned) -> None:
    """The handoff note: a `session.note` the lane's next brief and the pack can quote."""
    sid, _how = S.resolve(log, "")
    before = f" from session {PV.clean(cur.session) or '?'} (epoch {cur.epoch})" if cur else ""
    text = (
        f"[to {PV.clean(lane)}] adopted by control session {PV.clean(here.session)}{before}: "
        f"epoch {cur.epoch if cur else 0} -> {new.epoch}. Resume under the same identity: "
        f"DDFLOW_AGENT={PV.clean(lane)} ddflow lanes brief {PV.clean(lane)}"
    )
    log.append("session.note", sid, {"text": text, "item": "", "source": "adopt", "lane": lane})


def _vars(names: Sequence[str]) -> str:
    """Environment variable names, from the harness descriptors, for a message."""
    return "/".join(names) or "none"


def adopt(
    log: Any,
    cfg: Config,
    lane: str,
    here: PO.Instance | None,
    *,
    epoch: int | None = None,
    st: Any = None,
    holds_live_lease: bool = False,
    now: float | None = None,
) -> Adopted:
    """Take ``lane`` for ``here`` if its owner is an orphan: a compare-and-swap on the epoch.

    ``epoch`` is the epoch the caller read in `owners`; when the lane moved since, nothing is
    written. See the module doc for what is adoptable. The check and the write happen under the
    log's append lock, so two callers cannot both win."""
    if here is None:
        return Adopted(
            False,
            "this command runs under no known control session (no harness session file or "
            f"{_vars(HR.session_pid_vars())} and {_vars(HR.session_env_vars())}); "
            "run it from the control session",
            None,
        )
    at = CLOCK.wall() if now is None else now
    with (
        log_view_of(log),
        log.decide_then_append(lambda: latest(view_events(log)).get(lane)) as cur,
    ):
        why = _refusal(cfg, st, lane, cur, here, epoch, holds_live_lease, at)
        if why:
            return Adopted(False, why, None)
        new = _write(log, lane, here, "adopt", cur, cfg=cfg)
        if new is None:  # already this very process: nothing to change
            return Adopted(True, "", cur)
        if cur is None or new.epoch != cur.epoch:
            _handoff(log, lane, here, cur, new)
        return Adopted(True, "", new)


# --- fencing ---------------------------------------------------------------------------


def fenced(events: Sequence[Event], cfg: Config, lane: str, here: PO.Instance | None) -> str:
    """Why a write of ``lane`` by ``here`` is stale ('' when it is not): ``here`` owned the lane
    at an older epoch and another session owns it now. A caller that never owned the lane, or
    is its current owner by session id, is never fenced; ``[lane_owner] fence = off`` checks
    nothing."""
    if here is None or cfg.lane_owner.fence == "off":
        return ""
    return _stale(history(events).get(lane), lane, here)


def _stale(recs: list[Owned] | None, lane: str, here: PO.Instance) -> str:
    if not recs:
        return ""
    cur = _last_of_top(recs)
    if _same(cur, here):
        return ""
    # an owner at an older epoch, or at the SAME epoch when two clones both adopted and their logs
    # merged: the later record is the owner, the other is fenced from then on
    old = [r for r in recs if r is not cur and r.epoch <= cur.epoch and _same(r, here)]
    if not old:
        return ""
    return (
        f"lane {PV.clean(lane)} was adopted: your control session {PV.clean(here.session) or '?'} "
        f"owned it at epoch {old[-1].epoch}; session {PV.clean(cur.session) or '?'} owns it now at "
        f"epoch {cur.epoch}. Stop writing as {PV.clean(lane)}: the lane is no longer yours"
    )


def live_other_owner(
    events: Sequence[Event], cfg: Config, lane: str, here: PO.Instance | None
) -> str:
    """Why ``here`` may not claim as ``lane``: its latest owner is ANOTHER control session whose
    process is decidably alive on this host ('' when it may). Without it `record_claim` gave the
    second session epoch+1 and the two displaced each other in silence (CM-live-owner-claim-guard).

    Only a decided verdict refuses: a dead owner's name is taken over as before, an owner that
    cannot be checked from here (another host or pid namespace, launch-parent evidence only) is
    left to `adopt`'s own rules, the same session never conflicts, and ``[lane_owner] fence =
    off`` checks nothing. Nothing is signalled and nothing is written."""
    if here is None or cfg.lane_owner.fence == "off":
        return ""
    cur = latest(events).get(lane)
    if cur is None or cur.launch_parent or _same(cur, here) or _same_process(cur, here):
        return ""
    state, why = PO.verdict(cur.instance, here)
    if state != "alive":
        return ""
    name = PV.clean(lane)
    return (
        f"lane {name} is owned by control session {PV.clean(cur.session) or '?'} "
        f"(epoch {cur.epoch}), which is alive ({why}); claiming it from session "
        f"{PV.clean(here.session) or '?'} would displace it. Claim under a name of your own "
        f"(`ddflow --agent <your-lane> claim <item>`, `as_agent` over MCP), or ask that session "
        f"to release it; `ddflow lanes owners` shows who owns {name}"
    )


def live_other_owner_now(log: Any, cfg: Config, lane: str, here: PO.Instance | None) -> str:
    """`live_other_owner` against the log as it is NOW: what a claim asks again under the lock,
    so two sessions claiming one name at once cannot both pass an earlier snapshot."""
    if here is None or cfg.lane_owner.fence == "off":
        return ""
    return live_other_owner(log.read_all(), cfg, lane, here)


def not_the_claimer(
    events: Sequence[Event],
    cfg: Config,
    lane: str,
    here: PO.Instance | None,
    since: float = 0.0,
) -> str:
    """Why ``here`` is not the control session whose claim ``lane`` holds, '' when it is or
    when nothing says otherwise.

    For a caller that carries a lane's NAME without having said who it is (Bb065a37591): a
    tree-derived default name is shared by every process standing in that tree, so the name
    does not show that the caller made the claim. A claim records its control session with the
    lease (`record_claim`, under the grant's lock hold: Bd7bb244b65), so:

    * an owner on record that is another session, or a caller under no session ddflow can
      see: not the claimer;
    * NO owner on record and a caller that has a visible session: not the claimer either. Had
      this session claimed, the claim would say so; the claim was made under no visible
      session, or before owners were recorded;
    * no owner on record and a caller under no visible session: '' -- two session-less callers
      under one name cannot be told apart, and the name stands as it did.

    An owner record OLDER than the claim asked about (``since``, the lease's acquisition
    time) is not that claim's: every granted claim under a visible session writes or refreshes
    the record with the lease (`record_claim`), so a record from before the lease names a past
    owner of the name -- a session that claimed something else under it, or is gone -- and
    counts as no record. That is what keeps a session that owns the NAME from being taken for
    the claimer of a later claim somebody else made under it.

    '' as well when ``[lane_owner] fence = off``. With ``record_on_claim`` off no claim says
    who made it, so an absent (or older) record says nothing; an owner recorded WITH the claim
    is still compared (the knob stops new records, not the ones that exist)."""
    if cfg.lane_owner.fence == "off":
        return ""
    rec = latest(events).get(lane)
    if rec is not None and rec.at < since:
        rec = None  # older than the claim asked about: a past owner of the name, not this claim's
    if rec is None:
        if here is None or not cfg.lane_owner.record_on_claim:
            return ""
        return (
            f"no control session is on record for the claim under it, and this command runs "
            f"under session {PV.clean(here.session) or '?'}: had this session claimed, the claim "
            f"would say so"
        )
    if here is not None and _same(rec, here):
        return ""
    return (
        f"the claim under it was made by control session {PV.clean(rec.session) or '?'} "
        f"(epoch {rec.epoch}), not by this one"
    )


def heartbeat_check(log: Any, cfg: Config, events: Sequence[Event], lane: str) -> str:
    """What a lane's heartbeat does about owners: the fence's refusal text ('' to go on), and for
    a lane that has no owner yet, record this session as its first (epoch 1). One pass over the
    log's owner records."""
    here = current_instance(cfg)
    if here is None:
        return ""
    recs = history(events).get(lane)
    if not recs:
        record_claim(log, cfg, lane, here, first_only=True)
        return ""
    return _stale(recs, lane, here) if fence_refuses(cfg) else ""


def fence_refuses(cfg: Config) -> bool:
    """Whether a stale write is refused (else it is only reported)."""
    return cfg.lane_owner.fence == "refuse"
