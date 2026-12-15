"""`heartbeat` and `release`: keeping a lease alive and giving it back.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...core.model import DONE, fold
from ...infra import worktree as W
from ...services import drift_notice as DN
from ...services import eventcommit as EC
from ...services import healthwatch as HW
from ...services import identity as ID
from ...services import inbox as IB
from ...services import leasebreak as LB
from ...services import leases as L
from ...services import recall as RC
from ...services import session_note_report as FNR
from ...services import waits as WT
from ...services.approvals import wake as AW
from ...services.cleanup import stranded_text
from ...services.lanes import owner as OW
from ...services.leaseclock import localize
from ...services.logview import transaction_state
from .. import controllers as CA
from .._base import _load, events_of
from ..report import item_report
from .claim import _in_leased_tree, _new_report_count, _tree_of


def _owner_fenced(log, cfg, st) -> str:
    """A stale control session may not keep the lane alive: the fence's refusal ('' to go on);
    a lane with no owner yet gets this session as its first (`services.lanes.owner`)."""
    return OW.heartbeat_check(log, cfg, events_of(st) or log.read_all(), log.agent_id)


def heartbeat(
    repo: Path, item: str, *, agent: str = "", called_from: Path | None = None
) -> O.Outcome:
    """Renew a lease: one I hold, or the one that made the tree I am standing in.

    Identity is derived from the tree, so an agent working in the tree `claim` made for
    an item is usually NOT the identity that claimed it -- and was told "no lease held"
    by the one command it runs from where it works. `check_commit` already counts the
    lease that created this tree as mine; so does this. It renews on behalf of the
    holder, never taking the lease over, and standing in some OTHER tree renews nothing.
    """
    log, cfg, st = _load(repo, agent)
    if why := _owner_fenced(log, cfg, st):
        return O.refused(
            "lease.renewed",
            why,
            id=item,
            renewed=False,
            waiters=[],
            globs_withheld="",
            yield_requested="",
            recall="",
        )
    if not item:
        item, missing = _the_held_item(repo, st, log.agent_id, called_from)
        if missing is not None:
            return missing
    gone = st.items.get(item)
    if (early := _no_renewal(log, cfg, gone, item, events=events_of(st))) is not None:
        return early
    began = time.time()  # before the renewal: the lease is live at this instant once renewed
    renewed = L.renew(log, item)
    holder = log.agent_id  # whose lease the catch-up may point at the item
    hint = ""
    if not renewed:
        it = st.items.get(item)
        lease = it.lease if it else None
        if lease and _in_leased_tree(repo, lease.worktree, _tree_of(called_from or repo)):
            # Only a LIVE lease. Speaking for an expired one would resurrect a claim its
            # holder abandoned, and lock out whoever `recover` sent to take it over.
            if not lease.live(time.time(), cfg.lease.grace_s):
                hint = f"; its lease (held by {lease.holder}) has expired -- `claim {item}` again as {lease.holder}"
            else:
                renewed = L.renew(log, item, holder=lease.holder)
                holder = lease.holder
    if not renewed:
        broken = [n for n in LB.broken_notices(log.read_all(), log.agent_id) if n["item"] == item]
        if broken:  # the lease was taken from this agent: say so wherever it stands
            hint = "; " + LB.notice_text(broken[0])
    if renewed:
        withheld = _catch_up_globs(log, cfg, item, began, holder, st)
        return O.ok(
            "lease.renewed",
            id=item,
            renewed=True,
            waiters=_named(cfg, log, _waiters(repo, item)),
            globs_withheld=withheld,
            new_reports=_new_report_count(st, item),
            yield_requested=_yield_request(log, cfg, item),
            recall=_recheck(log, st, cfg, item),
            drift=_drift(repo, st, cfg, item),
            **_heard(repo, cfg, st, cfg.agent.id or log.agent_id),
        )
    return O.nothing(
        "lease.renewed",
        f"no lease held {item}{hint}",
        id=item,
        renewed=False,
        waiters=[],
        globs_withheld="",
        yield_requested="",
        recall="",
    )


def _drift(repo: Path, st, cfg, item: str) -> str:
    """The one-line "your base moved" notice for ``item``'s own tree, "" when none is due (once per
    change of the base's tip, `[sync].notify`). Never raises, never refuses."""
    it = st.items.get(item)
    lease = it.lease if it is not None else None
    if lease is None or not lease.worktree:
        return ""
    return DN.line(
        repo, W.load_path(repo, lease.worktree), "heartbeat", cfg=cfg, item_globs=list(it.globs)
    )


#: The word a finished item's note uses (`item is completed; nothing to renew`).
_STATE_WORD = {DONE: "completed"}


def _last_lease_event(log, item: str, events=None) -> str:
    """The kind of the newest lease event on ``item`` (waiting notices are not the lease's)."""
    kinds = [
        e.kind
        for e in (log.read_all() if events is None else events)
        if e.subject == item and e.kind.startswith("lease.") and e.kind != "lease.waiting"
    ]
    return kinds[-1] if kinds else ""


def _is_released(log, gone, item: str, events) -> bool:
    if gone is None or gone.terminal or gone.lease is not None or gone.removed:
        return False
    loaded = log.read_all() if events is None else events
    return _last_lease_event(log, item, loaded) == "lease.released" and not [
        n for n in LB.broken_notices(loaded, log.agent_id) if n["item"] == item
    ]


def _no_renewal(log, cfg, gone, item: str, events=None) -> O.Outcome | None:
    """The answer for an item whose lease must not be renewed, or None to renew."""
    finished = gone is not None and gone.terminal
    released = _is_released(log, gone, item, events)
    if finished or released:
        # A loop that outlives its item or its lease must not fail or extend anything
        # (LK-auto-heartbeat); a lease TAKEN from this agent still says so.
        why = (
            f"item is {_STATE_WORD.get(gone.state, gone.state)}"
            if finished
            else "item has no lease (released)"
        )
        return O.ok(
            "lease.renewed",
            id=item,
            renewed=False,
            note=f"{why}; nothing to renew",
            waiters=[],
            globs_withheld="",
            yield_requested="",
            recall="",
        )
    if (
        gone is not None
        and gone.removed
        and gone.lease
        and gone.lease.live(time.time(), cfg.lease.grace_s)
    ):
        # Renewing would keep a lease on an item nobody can finish (B71dedb76d2).
        ls = gone.lease
        return O.refused(
            "lease.renewed",
            stranded_text(
                item,
                ls.holder,
                ls.branch or gone.branch,
                ls.worktree,
                ls.clone,
                log.clone_id(create=False),
            ),
            id=item,
            renewed=False,
            waiters=[],
            globs_withheld="",
            yield_requested="",
            recall="",
        )
    return None


def _the_held_item(repo: Path, st, me: str, called_from) -> tuple[str, O.Outcome | None]:
    """The item to renew when none was named: the only one ``me`` holds (or whose tree this
    is), else the refusal that names the missing id and lists what is held."""
    here = _tree_of(called_from or repo)
    leased = [(i, it.lease) for i, it in st.items.items() if it.lease and not it.removed]
    held = sorted(i for i, ls in leased if ls.holder == me)
    whose = f"{me} holds"
    if not held:
        # The lease that made the tree I stand in is mine to renew: identity is the tree's.
        held = sorted(i for i, ls in leased if _in_leased_tree(repo, ls.worktree, here))
        whose = "this tree carries"
    if len(held) == 1:
        return held[0], None
    base = {
        "renewed": False,
        "waiters": [],
        "globs_withheld": "",
        "yield_requested": "",
        "recall": "",
    }
    if not held:
        return "", O.nothing(
            "lease.renewed",
            f"heartbeat needs an item id (`ddflow heartbeat <id>`), and {me} holds no lease.",
            **base,
        )
    return "", O.failed(
        "lease.renewed",
        f"heartbeat needs an item id: {whose} {len(held)} items -- "
        + ", ".join(f"`ddflow heartbeat {i}`" for i in held),
        **base,
    )


def _yield_request(log, cfg, item: str) -> str:
    """Why this holder is asked to yield ("" when it is not): another item waits for its
    files and it has shown no progress for `[lease].idle_max_s` (`services.leasebreak`)."""
    now = time.time()
    st = localize(fold(log.read_all(), strict=False), log, now)
    asked = [
        LB.yield_text(v)
        for v in LB.verdicts(st, cfg, log.read_all(), now, LB.tree_activity(log.root), log.root)
        if v.item == item
    ]
    asked.append(HW.stop_notice(st, item))  # the watchdog's stop request (DX-health-watch)
    return " ".join(t for t in asked if t)


def _recheck(log, st, cfg, item: str) -> str:
    """The mid-work lesson re-surfacing to show on this renewal (Bcd5871e71b), "" when none,
    or when a re-scoring is not due. Advisory: a lessons corpus that cannot be scored never
    stops a renewal, it just surfaces nothing -- but the `cadence.ran` is still recorded, so
    a scoring that raises does not make the next heartbeat re-score too (the very busy-loop
    the cadence exists to stop)."""
    if not RC.due(st, item, cfg, time.time()):
        return ""
    try:
        hits = RC.matched_lessons(st, item, cfg)
    except Exception:
        hits = []  # scored nothing: recorded below either way, so it stays bounded
    log.append(
        "cadence.ran",
        RC.cadence_id(item),
        {"result": str(len(hits)), "evidence": RC.run_note(hits)},
    )
    if not hits:
        return ""
    parts = []
    for rid, score in hits:
        les = st.lessons.get(rid)
        title = les.title if les else rid
        parts.append(f"{rid} ({score:.2f}) {title}")
    return (
        f"re-surfaced {len(hits)} pre-recorded lesson(s) still in force for {item}: "
        + "; ".join(parts)
    )


def _catch_up_globs(log, cfg, item: str, now: float, holder: str, loaded=None) -> str:
    """Point a just-renewed lease at the item's CURRENT globs and resources; "" or why
    it could not.

    `update --globs` retargets a LIVE lease and leaves a lapsed one for recovery, so an
    edit made while the lease had lapsed reached only the item. The heartbeat that then
    revived the lease kept its claim-time globs, and the commit hook reported the paths
    just added as unleased (Bb21d338f26). Now that the lease is live again it takes the
    item's globs -- through `plan_retarget`, the same overlap check as any widening, so
    paths another agent took in the meantime are withheld and the holder is told.
    Resources the same way, through the capacity check (B7f8060f2f5); each is caught up
    on its own, so a refusal of one does not hold back the other. A claim records its
    globs and resources on the item, so this never undoes the claim itself.

    ``now`` is when the renewal began. The revived lease keeps the TTL it was claimed with,
    so a process that took longer than that between renewing and catching up (a loaded
    machine, a short TTL) judged it lapsed again and silently caught up nothing
    (B8eb33fe297); the catch-up is judged at the renewal instead -- and only for the lease
    ``holder`` renewed: one that changed hands in that window (a takeover, a break) is not
    pointed at the item's values, which were never the new holder's.

    ``loaded`` is the state the caller already folded. A field it shows matching (the lease
    of ``holder`` carries what the item names) is not looked at again: the lock is taken, and
    the log re-read under it, only for a field that differs -- a no-op heartbeat holds the
    append lock for nothing (TX-heartbeat-catchup-lockfree). A state that went stale since
    is caught up by the next heartbeat. Only a lease LIVE in ``loaded`` is skipped, and
    `update --globs` retargets a live lease itself; a lapsed one (the only kind that can differ
    from its item) always takes the lock and the re-read.
    """

    why: list[str] = []
    for field in ("globs", "resources"):
        if _matches(loaded, item, holder, field, now, cfg.lease.grace_s):
            continue
        with transaction_state(log) as st:
            it = localize(st, log, now).items.get(item)
            lease = it.lease if it else None
            # Cleared to none is caught up too: a revived lease left on the old values
            # would keep holding them against every other agent.
            if lease is None or lease.holder != holder:
                continue
            if sorted(getattr(lease, field)) == sorted(getattr(it, field)):
                continue
            new = list(getattr(it, field))
            args = (new, None) if field == "globs" else (None, new)
            live, refusal, _accepted = L.plan_retarget(log, cfg, item, *args, now=now)
            if refusal:
                why.append(refusal)
            elif live is not None:
                L.retarget(log, item, live, *args)
    return "; ".join(why)


def _matches(st, item: str, holder: str, field: str, now: float, grace_s: float) -> bool:
    """True when ``st`` shows ``holder``'s LIVE lease already carrying the item's own ``field``.

    A lease that was lapsed in ``st`` is never "matching": `update --globs` leaves a lapsed
    lease alone, so an edit may have reached the item only, and may have landed after the load
    -- it takes the lock and the re-read, as before."""
    it = st.items.get(item) if st is not None else None
    lease = it.lease if it else None
    if lease is None or lease.holder != holder or not lease.live(now, grace_s):
        return False
    return sorted(getattr(lease, field)) == sorted(getattr(it, field))


def _waiters(repo: Path, item: str) -> list[dict[str, Any]]:
    """Who is blocked on `item` right now, from `ddflow wait` registrations.

    The holder's side of waking: at a heartbeat it is a reason to finish, narrow the
    globs, or release early; at a release or completion it is the list of agents this
    just woke. Advisory -- a registry that cannot be read is simply no waiters.
    """

    try:
        return WT.waiting_on(repo, item)
    except (OSError, ValueError, TypeError, AttributeError):
        return []  # advisory: a waiter's bad file must never stop a holder releasing


def _named(cfg, log, waiters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each waiter with whose agent it is, when the registry knows."""
    whose = CA.whose_agents(cfg, log, [w["agent"] for w in waiters])
    return [{**w, "whose": whose[w["agent"]]} if w["agent"] in whose else w for w in waiters]


def _inbox(repo: Path, cfg, agent: str, *, consume: bool) -> dict[str, Any]:
    """The caller's lane inbox as `{"wake": {...}}` ({} when empty): delivered at a heartbeat, only shown
    at a release or completion. Advisory, like `_waiters`."""
    try:
        got = IB.wake(
            repo,
            agent,
            ttl_s=cfg.lease.inbox_ttl_s,
            consume=consume,
            retain_s=cfg.lease.inbox_retain_s,
        )
        return {"wake": got} if got else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _heard(repo: Path, cfg, st, agent: str) -> dict[str, Any]:
    """The heartbeat's inbox delivery, after putting in what an ask of ours that ran out owes
    (no event says so)."""
    try:
        AW.notify(repo, cfg, st, agent=agent)
    except OSError as exc:  # said, never dropped: a lane waiting on this must not wait blind
        lost = IB.Message(
            to=agent,
            reason=AW.REASON,
            text=f"ddflow could not record the delivery of an ask's outcome ({exc}). If no "
            "message here says it, run `ddflow wait --asks mine` or `ddflow approvals list`.",
            sender="ddflow",
        )
        got = _inbox(repo, cfg, agent, consume=True).get("wake") or {}
        messages = [*got.get("messages", []), *IB.view([lost])]
        return {"wake": {"reason": got.get("reason") or AW.REASON, "messages": messages}}
    return _inbox(repo, cfg, agent, consume=True)


def _commit_events(log, cfg, reason: str, door: str = "complete") -> dict[str, str]:
    """`[log].commit_events` at a door (Bcd3512c891): see `eventcommit.commit_at`."""
    return EC.commit_at(log, cfg, door, reason)


def release(
    repo: Path,
    item: str,
    *,
    note: str = "",
    agent: str = "",
    force: bool = False,
    reason: str = "",
) -> O.Outcome:
    """Give up a lease. Another CLONE's live lease (B90b43dd2d8) is not released without
    ``force`` and a ``reason``, recorded on the release; an AGENT releasing a same-clone
    PEER agent's live lease needs the same (B59a07c283d), the operator releasing a crashed
    agent's lease stays unchanged."""
    log, cfg, _st = _load(repo, agent)
    refusal, forced = L.foreign_guard(
        log, cfg, item, force=force, reason=reason, what="releasing it"
    )
    if refusal:
        return O.refused("lease.released", refusal, id=item, released=False, woke=[])
    if ID.is_agent(agent):
        peer_refusal, peer_forced = L.peer_guard(
            log,
            cfg,
            item,
            force=force,
            reason=reason,
            what="releasing it",
            caller=log.agent_id,
        )
        if peer_refusal:
            return O.refused("lease.released", peer_refusal, id=item, released=False, woke=[])
        forced = forced or peer_forced
    note = "; ".join(filter(None, [forced, note]))
    # Read BEFORE letting go: a waiter wakes on the release and unregisters, and one
    # quick enough to do that before a read after it would never be reported.
    waiting = _waiters(repo, item)
    released = L.release(log, item, note=note, forced=bool(forced))
    if released:
        said = ""
        try:  # best-effort: released, never blocking (AM-final-report-note)
            rep = item_report(repo, item=item, agent=agent)
            fr = FNR.record(repo, item, agent=agent, report_body=(rep.data.get("text") or ""))
            if fr.exit and fr.kind == "final.report":
                said = fr.reason
        except FNR.SOFT_ERRORS as exc:  # informational only; say so, not silence
            said = f"no final report recorded ({type(exc).__name__})"
        committed = _commit_events(log, cfg, f"release {item}", "release")
        return O.ok(
            "lease.released",
            id=item,
            released=True,
            woke=waiting,
            **({"final_report": said} if said else {}),
            **_inbox(repo, cfg, cfg.agent.id or log.agent_id, consume=False),
            **committed,
        )
    return O.nothing("lease.released", f"no lease on {item}", id=item, released=False, woke=[])
