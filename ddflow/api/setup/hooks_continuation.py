"""The decisions the stop and session-end hooks make, beside `api.setup.hooks` (which routes them).

`_stop_at_end` (B-hy-stop-hooks, D-stop-auto-at-session-end-2026-11-26): the session-END hook pauses
what its agent holds with `stop --auto`. `_continuation` (P-agent-parity.continuation): at a stop,
ddflow decides whether the agent continues and shapes the reply its harness's `[continuation]`
mechanism takes. Split out of `hooks.py` to keep that file under the size ratchet.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import continuation as CC
from ...core.model import fold
from ...infra.log import bare_agent_id, default_agent_id
from ...services import continuation as CS
from ...services import harnessreg as HR
from ...services import hook_callers as HC
from ...services import identity as ID
from ...services import sessions as S
from ..lifecycle.leaving import stop as _leave


def _other_open_session(st: Any, agent: str, sid: str) -> str:
    """Another session of ``agent`` that has not ended ("" = none). Two sessions sharing one
    identity (the tree-derived default does) must not pause each other's work, and a quiet one
    (a long test run, a person reading) is still alive, so ANY open sibling counts: a crashed one
    that never ended only means the item waits for its lease to lapse, as before this hook."""
    others = sorted(
        s.id for s in st.sessions.values() if s.agent == agent and s.id != sid and not s.ended_at
    )
    return others[0] if others else ""


def _sibling_note(st: Any, agent: str, sid: str, check=None) -> str:
    """Why not to pause: another open session of ``agent`` ("" = none)."""
    other = (check or _other_open_session)(st, agent, sid)
    return f"another open session of {agent} ({other}) started" if other else ""


def _stop_at_end(
    repo: Path, cfg: Config, st: Any, sid: str, agent: str, why: str, check=None
) -> str:
    """The session-END hook leaves the agent's items correct: `stop --auto` pauses what it holds
    and lands nothing (D-stop-auto-at-session-end-2026-11-26). Never raises: whatever goes wrong
    becomes the hook's stderr note, because a hook must not fail the harness's exit."""
    try:
        if cfg.session.stop_at_end == "off":
            return ""
        check = check or _other_open_session  # the hook surface passes its own (a test seam)
        other = check(st, agent, sid)
        if other:
            return (
                f"ddflow hooks: another open session of {agent} ({other}) has not ended: nothing "
                f"paused at the end of {sid}"
            )
        # The session id and reason come from the harness: the reason is reduced to its fixed
        # word and the note is redacted for the committed log, as `close_ended` does.
        note, _n = S.redact(f"session {sid} ended ({S.end_reason(why)})", cfg)
        # The sibling question again, on stop's own fresh fold right before each pause: a session
        # of this agent that started after the check above keeps its item (Be404de308f).
        out = _leave(
            repo,
            agent=agent,
            auto=True,
            note=note,
            guard=lambda fresh: _sibling_note(fresh, agent, sid, check),
        )
        paused = list(out.data.get("paused") or [])
        kept = list(out.data.get("kept") or [])
        left = list(out.data.get("left") or [])
        # a WIP commit a hook or the tree refused stays in the tree: say so, by item
        unsaved = [
            f"{r.get('item')} kept its work uncommitted in its tree ({r.get('not_committed')})"
            for r in out.data.get("actions") or []
            if isinstance(r, dict) and r.get("not_committed")
        ]
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
        # a hook never fails the harness's exit
        return f"ddflow hooks: stop --auto at the session end failed: {type(exc).__name__}: {exc}"
    parts = [
        f"paused {', '.join(paused)}" if paused else "",
        f"left {', '.join(left)}" if left else "",
        f"kept {', '.join(kept)} (a session of {agent} started meanwhile)" if kept else "",
        *unsaved,
    ]
    text = "; ".join(x for x in parts if x)
    return f"ddflow hooks: stop --auto at the session end: {text}" if text else ""


def _lane_name(repo: Path, who: ID.AgentId) -> str:
    """The name a lane was called under, "" for the tree-derived default. The hook is handed the
    CLI's already resolved identity as its ``agent``, so the layer alone reads `explicit` for the
    default too: the derived names themselves are no lane's own (B-subagent-lane-uses-control-identity)."""
    if who.source == "derived" or who.id in (default_agent_id(repo), bare_agent_id(repo)):
        return ""
    return who.id


#: `user_mode` values a session's `pinned` release applies to (see services/continuation).
RELEASABLE = CS.RELEASABLE


def released(session, user_mode: str) -> bool:
    """Whether the session's own choice beats ``user_mode``: a mode the operator set, or the on
    phrase's release, which only counts while ``user_mode`` is one it releases (`off`/`ask`)."""
    return bool(session.mode) or (session.pinned and user_mode in RELEASABLE)


def user_scoped(inp: CC.Inputs, user_mode: str, session_set: bool) -> CC.Inputs:
    """A user-run session (no `lane.launched` note: ``inp.scope`` is empty) follows
    ``[continuation] user_mode`` over the project and harness modes, unless the operator set the
    session's own mode (the off/on phrases) or ``user_mode`` is `inherit`. A ddflow lane (scoped)
    never reads it: its latch is lane-private (B15de17e5f4). HYB-co-hook-scope."""
    if inp.scope or session_set or user_mode == "inherit":
        return inp
    return replace(inp, mode=user_mode)


def background_count(raw: dict[str, Any], field: str) -> int:
    """How many background subagents the harness's stop payload reports running, through the
    descriptor's ``[continuation] background_field`` (a count, a list or a map of them). 0 when the
    harness declares no such field or reports none: it is then unaffected."""
    got = raw.get(field) if field else None
    if isinstance(got, bool):
        return int(got)
    if isinstance(got, int | float):
        return max(0, int(got))
    if isinstance(got, list | tuple | dict):
        return len(got)
    return 0


def _continuation(repo: Path, agent: str, p, plan) -> tuple[str, str]:
    """(the prompt that keeps the agent going or "", a stderr note). Only a harness whose descriptor
    names a `[continuation]` mechanism ddflow can answer here is ever kept going."""
    h = HR.get(plan.harness)
    mech = h.continuation if h is not None else None
    if mech is None or mech.none or CS.emit(mech.mechanism, "") is None:
        return "", ""
    cfg = Config.load(repo)
    log, who = ID.open_log(repo, cfg, agent, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0))
    events = log.read_all()
    st = fold(events, strict=False)
    sid = S.harness_sid(p.session_id)
    if not sid:  # no session to count against: a continuation could not be bounded, so none
        return "", ""
    guard = bool(p.raw.get(mech.loop_guard)) if mech.loop_guard else False
    inp, session = CS.gather(
        repo,
        cfg,
        st,
        agent=who.id,
        sid=sid,
        harness=plan.harness,
        loop_guard_active=guard,
        events=events,
        lane=_lane_name(repo, who),
        background=background_count(p.raw, mech.background_field),
    )
    inp = user_scoped(
        inp, cfg.continuation.user_mode, released(session, cfg.continuation.user_mode)
    )
    d = CC.decide(inp)
    CS.record(repo, sid, session, d)
    if session.broken:
        return "", (
            f"ddflow hooks: the continuation state of {sid} could not be read: continuation is off "
            f"for this session until the operator says `{cfg.continuation.session_on_phrase}`"
        )
    if d.action == CC.CONTINUE:
        return d.prompt, ""
    if d.action == CC.NOTE:
        return "", f"ddflow: next step ({d.reason}): {d.prompt}"
    if inp.quota_pause or (
        inp.parked and not inp.ready
    ):  # unexpected stop: say why, never silently
        return "", f"ddflow: not continued: {d.reason}"
    return "", ""


def _ask_unfinished(repo: Path, p, plan, *, dry_run: bool) -> str:
    """What a stopping subagent is asked about its unfinished item, "" for nothing
    (`[continuation] unfinished_lane`). It is that lane whose name it claimed its lease with
    (`hook_callers`), and is asked only about an item that it named itself in a claim or a renewal; a
    subagent with no such name is let go. That it was asked is kept before the
    question goes out: where it cannot be kept, nothing is asked."""
    h = HR.get(plan.harness)
    mech = h.continuation if h is not None else None
    if mech is None or CS.emit(mech.mechanism, "") is None:
        return ""
    cfg = Config.load(repo)
    sub = HC.sub_id(p.raw)
    if cfg.continuation.unfinished_lane == "off" or not HC.name_of(repo, sub):
        return ""
    lane, named = HC.named_items(repo, sub)
    if lane != HC.name_of(repo, sub):  # kept by a ddflow that did not know of items
        return ""
    log = ID.open_log(repo, cfg, lane, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0))[0]
    events = log.read_all()
    guard = bool(p.raw.get(mech.loop_guard)) if mech.loop_guard else False
    inp, session = CS.unfinished(
        repo, cfg, fold(events, strict=False), agent=lane, sub=sub, named=named, harness=plan.harness,
        guard=guard, events=events,
    )  # fmt: skip
    if session.broken:  # it may hold that this lane was asked
        raise ValueError(f"what subagent {sub} was asked before could not be read")
    d = CC.ask_unfinished(inp)
    if d.forced and not dry_run:
        CS.record(repo, CS.sub_state(sub), session, d)
    return d.prompt


def _asked_unfinished(repo: Path, p, plan, *, dry_run: bool) -> dict[str, str]:
    """`_ask_unfinished`'s question (`proceed`) or a stderr `note`. A problem is the note, never a question that
    could be asked twice, and never a failure of the stop. Nothing goes to the event log."""
    try:
        return {"proceed": _ask_unfinished(repo, p, plan, dry_run=dry_run)}
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
        why = f"{type(exc).__name__}: {exc}"
        return {"note": f"ddflow hooks: the unfinished lane was not asked: {why}"}
