"""The continuation decision's inputs and its per-session state (P-agent-parity.continuation).

`gather` reads what `core.continuation.decide` needs for one agent at one stop: the items it holds
and the ready ones (the scheduler's own plan), its asks still waiting for the operator (the
approvals view), the harness's quota (only a limited profile, through the meters), the session's
consecutive-continuation count, and the mode (session over harness over project).

The session state is a small derived file per session under `.ddflow/local/continuation/`
(git-ignored, never the source of truth): the count of continuations since the operator last spoke
and the session's own mode. The prompt hook resets the count and reads the operator's
`session_off_phrase` / `session_on_phrase`; nothing else writes it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import continuation as C
from ..core.events import Event
from ..core.schedule import plan as schedule_plan
from ..infra.fsio import Unreadable, atomic_write, read_json
from . import meters, quota, waiting
from . import meters_base as B
from . import quota_eval as QE
from .approvals import view as AV
from .gates import running
from .lanes import jobwait, reuse

STATE_DIR = Path(".ddflow") / "local" / "continuation"
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


#: `user_mode` values the on phrase releases a user session from (`auto` already enables it, so a
#: release would hand it back to a project `off`; `inherit` has nothing to release from).
RELEASABLE = ("off", "ask")


@dataclass(frozen=True)
class SessionState:
    count: int = 0
    mode: str = ""  #: "" = no session override
    broken: bool = False  #: the cache was there but unreadable (read as off, and said so)
    #: ready item -> times offered to this session; at `max_reoffers` it is parked. Kept across
    #: the operator's prompts (they reset `count`), dropped when the item leaves the ready set.
    offers: dict[str, int] = field(default_factory=dict)
    final: bool = False  #: the managed lane's one final stop-and-report message was sent
    #: which blocker generation `final` was sent for (the item, its launches and its unblocks, as
    #: `_scan` keys them): any change, a resume, a relaunch or another item, re-arms the latch even
    #: when no stop hook ran between that and the next blocker
    final_gen: str = ""
    #: the operator said the on phrase while `[continuation] user_mode` is set: a user-run session
    #: is then released from it (HYB-co-hook-scope); a lane never reads it, and the mode itself
    #: stays unpinned so a later project change still reaches the session
    pinned: bool = False
    #: when the operator last spoke in this session (the committed log's own timestamp format): a
    #: decline recorded before it is spent. "" = no prompt seen since the state began.
    prompted_at: str = ""
    waited: int = 0  #: stops spent waiting on background subagents since the operator last spoke


def _stamp() -> str:
    """Now in the committed log's own timestamp format, so it orders against an event's `ts`."""
    return datetime.fromtimestamp(CLOCK.wall(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _path(repo: Path, sid: str) -> Path:
    return Path(repo) / STATE_DIR / f"{_SAFE.sub('-', sid)[:120]}.json"


def load_state(repo: Path, sid: str) -> SessionState:
    path = _path(repo, sid)
    if not path.exists():
        return SessionState()  # a session ddflow has not continued yet
    got = read_json(path)
    if isinstance(got, Unreadable) or not isinstance(got, dict):
        # a cache that is there but unreadable may have held `off` or a reached cap: the safe
        # reading is off for this session until the operator says the on phrase
        return SessionState(count=0, mode="off", broken=True)
    count = got.get("count")
    mode = got.get("mode")
    offers = got.get("offers")
    return SessionState(
        count=count if isinstance(count, int) and count >= 0 else 0,
        mode=mode if mode in C.MODES else "",
        offers={
            k: v
            for k, v in (offers if isinstance(offers, dict) else {}).items()
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0
        },
        final=got.get("final") is True,
        # a latch saved before the generation existed reads 0: at worst one extra final message for
        # a lane that had resumed once (a swallowed second blocker would be the worse error)
        final_gen=got["final_gen"] if isinstance(got.get("final_gen"), str) else "",
        pinned=got.get("pinned") is True,
        prompted_at=got["prompted_at"] if isinstance(got.get("prompted_at"), str) else "",
        waited=got["waited"] if isinstance(got.get("waited"), int) and got["waited"] > 0 else 0,
    )


def save_state(repo: Path, sid: str, st: SessionState) -> None:
    path = _path(repo, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(
        path,
        json.dumps(
            {
                "count": st.count,
                "mode": st.mode,
                "offers": st.offers,
                "final": st.final,
                "final_gen": st.final_gen,
                "pinned": st.pinned,
                "prompted_at": st.prompted_at,
                "waited": st.waited,
            }
        )
        + "\n",
    )


def _norm(text: str) -> str:
    """A phrase as compared: case, surrounding space and trailing `.`/`!` ignored, both sides."""
    return (text or "").strip().lower().rstrip(".!").strip()


def _on_note(user_mode: str, now: str) -> str:
    """What the on phrase says it did. ``now`` is the project/harness mode a session returns to."""
    note = f"continuation for this session follows the configuration again (mode {now})"
    if user_mode in ("auto", "ask"):  # `user_mode` still decides a user-run session's stops
        note += f"; a user-run session follows `user_mode` ({user_mode}) instead"
    if user_mode in RELEASABLE:  # the on phrase also releases a user session
        note = (
            f"continuation for this session is on (mode {now}; a user-run session is released from "
            "`user_mode`, a ddflow lane never read it)"
            if now != "off"
            else "continuation stays off here: the configured mode (project or harness) is off, so "
            "the on phrase only releases a user-run session from `user_mode` (a ddflow lane "
            "never read it)"
        )
    return note


def _pinned_after(st: SessionState, *, off: bool, release: bool, user_mode: str) -> bool:
    """The release flag after a prompt: the off phrase ends it, the on phrase sets it while
    ``user_mode`` is one it releases a session from."""
    pinned = st.pinned and not off
    return True if release and user_mode in RELEASABLE else pinned


def on_prompt(repo: Path, cfg: Config, sid: str, prompt: str, harness: str = "") -> str:
    """The operator spoke: the consecutive count starts again, and a prompt that IS the session
    off (or on) phrase sets the session's mode. Returns what changed ("" when nothing did)."""
    if not sid:
        return ""
    st = load_state(repo, sid)
    said = _norm(prompt)
    mode = st.mode
    note = ""
    off_p = _norm(cfg.continuation.session_off_phrase)
    on_p = _norm(cfg.continuation.session_on_phrase)
    clash = (
        " (continuation.session_on_phrase reads the same as the off phrase, so it cannot turn "
        "it back on: set two different phrases)"
        if off_p == on_p
        else ""
    )
    if said == off_p:  # the off switch always works, even when the two phrases collide
        mode, note = "off", "continuation off for this session" + clash
    elif said == on_p:
        mode = ""
        note = _on_note(cfg.continuation.user_mode, mode_for(cfg, harness, SessionState()))
    offers = {} if said == on_p and said != off_p else st.offers  # the on phrase unparks too
    # the on phrase also lets a lane with a blocker be told again (a colliding phrase is the off
    # switch: it leaves the latch alone)
    final = st.final and not (said == on_p and said != off_p)
    on_only = said == on_p and said != off_p  # a colliding phrase is the off switch
    pinned = _pinned_after(
        st, off=said == off_p, release=on_only, user_mode=cfg.continuation.user_mode
    )
    # the operator spoke: a decline recorded so far is spent (always saved, a decline is a record)
    save_state(
        repo,
        sid,
        replace(
            st,
            count=0,
            mode=mode,
            broken=False,
            offers=offers,
            final=final,
            pinned=pinned,
            prompted_at=_stamp(),
            waited=0,
        ),
    )
    return note


def mode_for(cfg: Config, harness: str, session: SessionState) -> str:
    """Session over harness over project."""
    return session.mode or cfg.continuation.harness_modes.get(harness) or cfg.continuation.mode


#: The recorded states that end a managed lane's work on its item: a pause, a block, a park (the
#: lane's own blocker records) or the item's end.
_BLOCKERS = {"item.paused": "paused", "item.blocked": "blocked", "lane.parked": "parked"}
_ENDED = {"item.completed": "completed", "item.abandoned": "abandoned"}


_REDACTED = re.compile(r"\[REDACTED(?::[^\]]*)?\]")
_MIN_LITERAL = 3  #: literal characters a redacted name must keep to stand for an agent


def _named(who: object, agent: str, event_agent: str) -> bool:
    """Whether a launch note is ``agent``'s. The note's text is committed redacted (a hostname in
    the agent id becomes `[REDACTED:hostname]`, Bd3bce6e4e2), so the event's own `agent` field
    (never redacted) counts too: it is the lane's own when the lane wrote the note, the
    controller's when the scheduler did. A redacted name is read as a pattern, each marker standing
    for any text; the agent must fit it (the literal parts contradict anyone else, whoever recorded
    the note) and, when the note is attributed to another agent that fits it too, it is that
    lane's, not ``agent``'s. A name too redacted to be a pattern (under `_MIN_LITERAL` literal
    characters) is read from the event's agent alone. A name left in the clear in the body always
    wins over the event's agent."""
    if not agent:
        return False
    if who == agent:
        return True
    redacted = isinstance(who, str) and _REDACTED.search(who) is not None
    if isinstance(who, str) and who and not redacted:
        return False  # the body names another lane in the clear: the event's agent is not it
    if not redacted:
        return event_agent == agent
    parts = _REDACTED.split(str(who))
    if sum(len(p) for p in parts) < _MIN_LITERAL:
        return event_agent == agent  # too little left to read as a pattern: only the event says
    fits = re.compile(".+".join(re.escape(p) for p in parts))
    if fits.fullmatch(agent) is None:
        return False  # the literal parts of the body contradict this agent, whoever recorded it
    return event_agent in ("", agent) or fits.fullmatch(event_agent) is None


def _launch_of(events: Sequence[Event], agent: str) -> tuple[str, int, int]:
    """(the item, the index, how many) of ``agent``'s newest `lane.launched` note and the number
    of its launch notes, ("", -1, 0) when none."""
    scope, at, n = "", -1, 0
    for i, ev in enumerate(events):
        if ev.kind != "session.note" or ev.data.get("source") != "lane-launch":
            continue
        text = str(ev.data.get("text") or "")
        if not text.startswith("lane.launched "):
            continue
        try:
            who = json.loads(text[len("lane.launched ") :]).get("agent")
        except (ValueError, AttributeError):
            who = None  # an unreadable body: the event's own agent may still name the lane
        if _named(who, agent, ev.agent):
            scope, at, n = str(ev.data.get("item") or ev.subject or ""), i, n + 1
    return scope, at, n


def _unblocks(ev: Event, agent: str) -> bool:
    """Whether ``ev`` lifts a blocker of the lane: an unblock, a resume or the lane's own re-claim."""
    return ev.kind in ("item.unblocked", "lane.resumed") or (
        ev.kind == "lease.acquired" and ev.agent == agent
    )


def _scan(events: Sequence[Event], agent: str) -> tuple[str, str, str]:
    """(the item a ddflow-launched lane ``agent`` is scoped to, its recorded blocker), both "" for
    an agent ddflow did not launch (a user-run session). The launch record is the `lane.launched`
    audit note the launcher writes; the blocker is the newest pause/block/park record of that item
    after the launch, or "completed" once the item has ended. A pause/block/park that names no
    holder counts as the lane's own, by whoever recorded it: a controller parking the lane's item
    latches the lane on purpose (the item is stopped, so the lane reports rather than moves on);
    one naming another holder is ignored. The third is the latch generation key: the item, its launches and its unblocks."""
    scope, at, launches = _launch_of(events, agent)
    if not scope:
        return "", "", ""
    blocked = ""
    # the generation key changes with the item, every launch note and every unblock of the item
    unblocks = sum(1 for ev in events if ev.subject == scope and _unblocks(ev, agent))
    gen = f"{scope}:{launches}:{unblocks}"
    for ev in events[at + 1 :]:
        if ev.subject != scope:
            continue
        if ev.kind in _ENDED:
            return scope, _ENDED[ev.kind], gen
        mine = ev.data.get("holder") in ("", None, agent) or ev.agent == agent
        if ev.kind in _BLOCKERS and mine:
            blocked = _BLOCKERS[ev.kind]
        elif _unblocks(ev, agent):
            blocked = ""
    return scope, blocked, gen


def lane_scope(events: Sequence[Event], agent: str) -> tuple[str, str]:
    """(the item a ddflow-launched lane ``agent`` is scoped to, its recorded blocker); see `_scan`."""
    scope, blocked, _ = _scan(events, agent)
    return scope, blocked


def _narrow(
    events: Sequence[Event], agent: str, held: tuple[str, ...], ready: tuple[str, ...]
) -> tuple[str, str, tuple[str, ...], tuple[str, ...]]:
    """(scope, blocker, held, ready): a managed lane is scoped to its one item (B15de17e5f4), so
    nothing else is held for it or offered; any other agent passes through unchanged."""
    scope, blocked = lane_scope(events, agent)
    if not scope:
        return "", "", held, ready
    return scope, blocked, tuple(i for i in held if i == scope), ()


def _held(st: Any, cfg: Config, agent: str) -> tuple[str, ...]:
    """The open items ``agent`` holds under a LIVE lease (the scheduler's own test: an expired
    lease the fold keeps for recovery is not held), most urgent first (priority, then id)."""
    live = st.active_leases(CLOCK.wall(), cfg.lease.grace_s)
    mine = [
        st.items[iid]
        for iid, lease in live.items()
        if lease.holder == agent and not st.items[iid].removed and not st.items[iid].terminal
    ]
    return tuple(it.id for it in sorted(mine, key=lambda it: (it.priority, it.id)))


def _shared_identity(st: Any, agent: str, sid: str) -> bool:
    """Another session of ``agent`` has not ended: its held items may be that session's work, so
    this one is never told to continue them (r-no-silent-limbo: nothing through a shared
    identity); ready work, which a claim guards, is still offered."""
    return any(s.agent == agent and s.id != sid and not s.ended_at for s in st.sessions.values())


def _ready(st: Any, cfg: Config, agent: str) -> tuple[str, ...]:
    p = schedule_plan(st, cfg, now=CLOCK.wall(), agent=agent)
    return tuple(it.id for it in p.ready)


DECLINE_SOURCE = "continuation-decline"
_DECLINE_PREFIX = "continuation.declined "


def decline_text(reason: str) -> str:
    return _DECLINE_PREFIX + reason.strip()


def declined(events: Sequence[Event], agent: str, since: str = "") -> str:
    """The reason of ``agent``'s decline in force, "" when none. A decline (`session decline`, a
    `session.note` of source `continuation-decline`) holds from its record until the operator's
    next prompt (``since``: the session's `prompted_at`) or until the agent takes an item (its
    next lease): both end it, so it never outlives a change of situation or becomes a standing
    switch."""
    if not agent:
        return ""
    reason = ""
    for ev in events:
        if ev.agent != agent:
            continue
        if ev.kind == "lease.acquired":
            reason = ""
        elif ev.kind == "session.note" and ev.data.get("source") == DECLINE_SOURCE:
            text = str(ev.data.get("text") or "")
            if text.startswith(_DECLINE_PREFIX) and (not since or ev.ts > since):
                reason = text[len(_DECLINE_PREFIX) :].strip() or "no reason given"
    return reason


def _waiting(st: Any, agent: str) -> tuple[str, ...]:
    return tuple(r["id"] for r in AV.waiting_for_a_person(st) if r.get("requested_by") == agent)


def quota_pause(cfg: Config, harness: str) -> str:
    """Why the harness's declared quota says pause, "" when it says run. No quota store, or only
    unlimited / unknown profiles: run. A store that cannot be read fails CLOSED (a quota ddflow
    cannot evaluate may already be at its limit), with the reason. A window no meter measures
    follows the quota decision's own rule (quota_eval, D-quotas-governor): it has no fraction and
    never pauses, so continuation goes on exactly as the scheduler's quota check would."""
    if not cfg.continuation.check_quota or not harness:
        return ""
    try:
        profiles = [
            p
            for s, p in quota.load().items()
            if s.startswith(f"agent:{harness}/") and p.state == "limited"
        ]
        if not profiles:
            return ""
        ctx = B.context(cfg)
        readings = meters.read_all(ctx)
        for p in profiles:
            evals = QE.evaluate(p, readings, ctx.now, harness)
            d = QE.decide(
                evals,
                cfg.continuation.quota_pause_at,
                ctx.now,
                float(cfg.quota.sample_interval_s or 300),
            )
            if d.action == "pause":
                return d.reason
    except (OSError, ValueError, LookupError, quota.QuotaError) as exc:
        # a quota ddflow cannot evaluate may already be at its limit: not a reason to push on
        return f"the quota could not be read ({type(exc).__name__}: {exc})"
    return ""


def _renewed(repo: Path, sid: str, session: SessionState, background: int) -> SessionState:
    """``session`` with its wait count renewed (and saved) once the harness reports no running
    background subagent: the next episode starts a fresh budget."""
    if background > 0 or not session.waited or not sid:
        return session
    fresh = replace(session, waited=0)
    save_state(repo, sid, fresh)
    return fresh


def gather(
    repo: Path,
    cfg: Config,
    st: Any,
    *,
    agent: str,
    sid: str,
    harness: str,
    loop_guard_active: bool,
    events: Sequence[Event] = (),
    lane: str = "",
    background: int = 0,
) -> tuple[C.Inputs, SessionState]:
    session = load_state(repo, sid)
    held = () if _shared_identity(st, agent, sid) else _held(st, cfg, agent)
    ready = _ready(st, cfg, agent)
    # An offer the session has not taken in `max_reoffers` stops is parked: it declined, and the
    # hook offering it again after every answer only burns turns (B0907ca5961).
    cap = cfg.continuation.max_reoffers
    # kept while the item is still open work this session has not taken: a park outlives a spell
    # of not being ready (a peer's lease, an unmerged parent), or the budget would renew at every
    # flip; dropped once the item is gone, finished, or held by this agent (it took the offer)
    session = _renewed(repo, sid, session, background)
    session = replace(
        session,
        offers={
            k: v
            for k, v in session.offers.items()
            if k not in held
            and k in st.items
            and not st.items[k].removed
            and not st.items[k].terminal
        },
    )
    scope, blocked, held, ready = _narrow(events, agent, held, ready)
    session = _unlatch(repo, sid, session, events, agent)
    parked: tuple[str, ...] = ()
    if cap > 0:
        parked = tuple(i for i in ready if session.offers.get(i, 0) >= cap)
        ready = tuple(i for i in ready if i not in parked)
    if not held and not scope:
        step = reuse.next_for(repo, cfg, events, agent, ready)
        if step and step.item:
            ready = (step.item, *(item for item in ready if item != step.item))
    inp = C.Inputs(
        mode=mode_for(cfg, harness, session),
        held=held,
        ready=ready,
        quota_pause=quota_pause(cfg, harness),
        waiting=_waiting(st, agent),
        consecutive=session.count,
        max_consecutive=cfg.continuation.max_consecutive,
        max_waits=cfg.continuation.max_waits,
        loop_guard_active=loop_guard_active,
        loop_guard=cfg.continuation.loop_guard,
        off_phrase=cfg.continuation.session_off_phrase,
        on_phrase=cfg.continuation.session_on_phrase,
        parked=parked,
        scope=scope,
        blocked=blocked,
        final_sent=session.final,
        lane=lane,
        declined=declined(events, agent, session.prompted_at),
        background=max(0, background),
        waited=session.waited,
    )
    return inp, session


def unfinished(
    repo: Path, cfg: Config, st: Any, *, agent: str, sub: str, named: Collection[str], harness: str, guard: bool,
    events: Sequence[Event],
) -> tuple[C.Inputs, SessionState]:  # fmt: skip
    """What `core.continuation.ask_unfinished` needs of the lane ``agent``, which is the subagent
    ``sub``: the items it holds and ``named`` itself, without those it was asked about before (`SessionState.offers` of
    the subagent's own state), those a live gate run or a job of its own works on and those whose claim is
    queued behind another's files."""
    session = load_state(repo, sub_state(sub))
    since = running.running_since(repo)
    queued = {w.item for w in waiting.waiters(st, cfg, CLOCK.wall()) if w.holder == agent}
    held = tuple(
        i
        for i in _held(st, cfg, agent)
        if i in named
        and i not in session.offers
        and i not in queued
        and not since(i)
        and not jobwait.own_live_jobs(st.jobs, i, agent)
    )
    inp = C.Inputs(
        mode=mode_for(cfg, harness, session),
        held=held,
        quota_pause=quota_pause(cfg, harness),
        waiting=_waiting(st, agent),
        loop_guard_active=guard,
        lane=agent,
        declined=declined(events, agent),
    )
    return inp, session


def sub_state(sub: str) -> str:
    """The name of a subagent's own state: no session's, whose id never starts so."""
    return f"subagent-{sub}"


def relatch(session: SessionState, blocked: str, gen: str) -> SessionState:
    """The final-message latch only holds for the blocker it was sent for: a lane unblocked since
    (a resume, a re-claim; seen now, or only as a count that moved while no stop hook ran) is told
    afresh when it meets a second blocker. While no latch is set it just tracks the count."""
    if session.final and (not blocked or gen != session.final_gen):
        return replace(session, final=False, final_gen=gen)
    return session if session.final else replace(session, final_gen=gen)


def _unlatch(
    repo: Path, sid: str, session: SessionState, events: Sequence[Event], agent: str
) -> SessionState:
    """``session`` re-armed (and saved) per `relatch` when ``agent`` is a scoped managed lane."""
    scope, blocked, gen = _scan(events, agent)
    fresh = relatch(session, blocked, gen) if scope else session
    if fresh != session and sid:
        save_state(repo, sid, fresh)
    return fresh


def record(repo: Path, sid: str, session: SessionState, decision: C.Decision) -> None:
    """A forced continuation counts one, and the ready item it offered counts one offer; a STOP that
    waits on background subagents counts one waited stop (`waited`, bounded by `max_waits`); any
    other answer leaves the counts as they are (the offers already pruned are saved)."""
    if not sid:
        return
    offers = dict(session.offers)
    if decision.forced and decision.item:
        offers[decision.item] = offers.get(decision.item, 0) + 1
    count = session.count + 1 if decision.forced else session.count
    final = session.final or decision.final
    waited = session.waited + 1 if decision.waiting else session.waited
    if (
        decision.forced
        or decision.waiting
        or final != session.final
        or offers != load_state(repo, sid).offers
    ):
        save_state(
            repo, sid, replace(session, count=count, offers=offers, final=final, waited=waited)
        )


#: The stdout each `[continuation].mechanism` takes to keep the agent going (None: ddflow has no
#: reply for it: `none`, and `followup-message`/`plugin-agent-end`, which answer elsewhere).
#: `plugin-idle-prompt`: the project plugin (`swarm.projectplugin`) re-prompts the idle session
#: with `continue`; `external-driver`: the driver that launched the agent reads `reinvoke` and
#: starts the agent again with that prompt (a harness with no hook of its own to keep it going).
def emit(mechanism: str, text: str) -> str | None:
    if mechanism == "stop-hook-block":
        return json.dumps({"decision": "block", "reason": text})
    if mechanism == "plugin-idle-prompt":
        return json.dumps({"continue": text})
    if mechanism == "external-driver":
        return json.dumps({"reinvoke": text})
    return None
