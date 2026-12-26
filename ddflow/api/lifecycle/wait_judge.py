"""`wait`'s judgement of one call: what it is waiting for and what it answers (split out of `wait.py`, r-small-files)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core.admission import conflicts, shared_globs
from ...core.clock import WAIT_MAX_S  # noqa: F401  (re-exported by lifecycle/__init__)
from ...core.defaults import DEFAULT_WAIT_TIMEOUT_S  # noqa: F401  (re-exported by lifecycle/__init__)
from ...core.model import ABANDONED, DONE, REVIEW
from ...core.plain import plain
from ...core.schedule import Blocked, plan
from ...infra.log import EventLog
from ...services import leases as L
from ...services import waiting as WG
from ...services.leases import expired_overlap as EO
from .planning import plan_for
from .reservations import (
    STILL_RUNS,
    WAITABLE,
    _blocking_leases,
    _claim_blocker,
    _clears_on_release,
    _in_motion,
    _occupied,
    _queued_blocker,
)


def _judge_held(st, cfg, it, me: str, now: float, globs, out: dict[str, Any]) -> dict[str, Any]:
    """`_judge_wait` for an item the caller already holds.

    Holding the item is not holding the globs a widening names: `update --globs` refuses
    what another live lease covers, so READY would be followed by a refusal
    (B-wait-globs-held). Without explicit globs, a widening the caller asked for and was
    refused (its standing `lease.waiting`) is what READY must promise (B3330502cb9)."""
    if globs is None:
        globs = _widening_ask(st, cfg, it, me, now)
    clash = L.glob_clash(st, cfg, it, me, list(globs), now) if globs else None
    if clash is None:
        queued = _queued_blocker(st, cfg, it, me, it.lease, list(globs), now) if globs else None
        if queued is not None:  # an earlier queued waiter asked for those files first
            return {**out, "status": "blocked", "why": f"{it.id}: {queued.detail}",
                    "waiting_on": list(queued.waiting_on), "blocked": [plain(queued)]}  # fmt: skip
        return {**out, "status": "ready", "why": f"you already hold {it.id}", "ready": [it.id]}
    other_id, lz, pair = clash
    detail = f"globs overlap {other_id} held by {lz.holder} ({pair[0]} vs {pair[1]})"
    return {
        **out,
        "status": "blocked",
        "why": f"{it.id}: {detail}",
        "waiting_on": [other_id],
        "blocked": [plain(Blocked(it.id, "conflict", detail, [other_id]))],
    }


def _widening_ask(st, cfg, it, me: str, now: float) -> list[str] | None:
    """The held globs plus those of ``me``'s standing refused widening of ``it`` (an
    `update --add-globs` refused and recorded as waiting), or None when there is none."""
    w = WG.standing(st, cfg, now).get(it.id)
    if not w or w.get("holder") != me or it.lease is None:
        return None
    held = list(it.lease.globs)
    return held + [g for g in w["globs"] if g not in held]


def _overlap_note(st, cfg, me: str, it, kind: str, now: float, repo: Path | None) -> str:
    """The `globs overlap X offered in this plan` detail `next --phase <its phase>` reports
    for ``it``, or "". `claim` of a named item ignores the offered-overlap, so
    `_claim_blocker` alone calls it claimable; the plan scoped to the item's own phase is
    the part of `next`'s answer a named claim does not reflect."""
    if repo is None:
        return ""
    p = plan_for(
        repo,
        EventLog(repo, me, log_cfg=cfg.log),
        cfg,
        st,
        purpose="offer",
        kind=kind,
        phase=it.parent or "",
        agent=me,
        now=now,
    )
    if it.id not in p.overlapped:
        return ""
    for b in p.blocked:
        if b.item == it.id and b.reason == "conflict" and "offered in this plan" in b.detail:
            return b.detail
    return ""


def _finished_verdict(it, item: str, out: dict[str, Any]) -> dict[str, Any] | None:
    """The hopeless verdict for an item that is removed, done, abandoned or in review, else None."""
    if it is None or it.removed:
        return {**out, "status": "hopeless", "why": f"{item} was removed from the queue"}
    if it.state in (DONE, ABANDONED):
        return {**out, "status": "hopeless", "why": f"{item} is already {it.state}"}
    if it.state == REVIEW:
        return {
            **out,
            "status": "hopeless",
            "why": f"{item} is in review: its reviewers have it, not an agent. "
            f"`ddflow pr sync` brings it back if they request changes.",
        }
    return None


def _blocked_verdict(
    st, item: str, b, out: dict[str, Any], live, others, me: str
) -> dict[str, Any]:
    """The verdict for a claim that ``b`` blocks: hopeless unless another agent's progress can
    clear it (`_judge_wait`'s tail)."""
    out["blocked"] = [plain(b)]
    if b.reason == "expired":
        return {**out, "status": "hopeless", "why": b.detail}
    # No "cap reached" blocker arrives here: the parallelism cap trims `plan`'s ready
    # LIST and `claim` does not apply it to a named item, so `_claim_blocker` never
    # returns it (pinned by test_a_cap_blocked_item_wait_agrees_with_claim). Only the
    # any-wait meets the cap, in `_blocking_leases`.
    if b.reason not in WAITABLE:
        return {
            **out,
            "status": "hopeless",
            "why": f"{item}: {b.reason} — {b.detail}. That does not clear when another "
            f"agent finishes; someone has to act on it.",
        }
    if b.reason == "resources":
        theirs = sorted(i for i, lz in others.items() if lz.resources)
        if not theirs:
            held = sorted(i for i, lz in live.items() if lz.holder == me and lz.resources)
            return {
                **out,
                "status": "hopeless",
                "why": f"{item}: {b.detail}, and only "
                + (f"{', '.join(held)}, which YOU hold," if held else "nobody")
                + " holds that resource. Finish or release it first; waiting on "
                "yourself never ends.",
            }
        return {
            **out,
            "status": "blocked",
            "why": f"{item}: {b.reason} — {b.detail}",
            "waiting_on": theirs,
        }
    if b.reason == "conflict":
        return {
            **out,
            "status": "blocked",
            "why": f"{item}: {b.detail}",
            "waiting_on": b.waiting_on,
        }
    held_by_me = [d for d in b.waiting_on if d in live and live[d].holder == me]
    if held_by_me:
        return {
            **out,
            "status": "hopeless",
            "why": f"{item} waits on {', '.join(held_by_me)}, which YOU hold. "
            f"Finish that first; waiting on yourself never ends.",
        }
    moving = [d for d in b.waiting_on if _in_motion(st, d, others)]
    if not moving:
        return {
            **out,
            "status": "hopeless",
            "why": f"{item} waits on {', '.join(b.waiting_on) or 'its dependencies'}, "
            f"and nobody is working on them. Take one of them instead of waiting.",
        }
    return {**out, "status": "blocked", "why": f"{item}: deps — {b.detail}", "waiting_on": moving}


def _judge_wait(
    st,
    cfg,
    me: str,
    item: str,
    phase: str,
    kind: str,
    globs: list[str] | None = None,
    repo: Path | None = None,
    *,
    now: float,
) -> dict[str, Any]:
    """Can the caller start work NOW, must it wait, or would waiting never end?

    Returns {"status": "ready"|"blocked"|"hopeless", "why", "waiting_on", "ready",
    "blocked"}. "hopeless" is the case that matters most: a wait that no other agent's
    progress can end is a stall dressed as patience, so it is refused up front with the
    move that WOULD help.
    """
    live = st.active_leases(now, cfg.lease.grace_s)
    others = {i: lz for i, lz in live.items() if lz.holder != me}
    if not item:
        return _judge_any(st, cfg, me, phase, kind, now, live, repo)
    it = st.items.get(item)
    out: dict[str, Any] = {"why": "", "waiting_on": [], "ready": [], "blocked": []}
    if (done := _finished_verdict(it, item, out)) is not None:
        return done
    mine = live.get(item)
    if mine is not None and mine.holder == me:
        return _judge_held(st, cfg, it, me, now, globs, out)
    b = _claim_blocker(st, cfg, it, me, live, now, globs=globs, repo=repo)
    if b is None:
        # A NAMED claim of the item ignores the plan's offered-overlap, so the claim will
        # succeed and READY stays truthful; `next` withholds it when it overlaps an item
        # offered in the same plan. Name both (B-wait-ready-contradicts-next-blocked):
        # READY, plus the plan-level conflict `next` would report.
        out["note"] = _overlap_note(st, cfg, me, it, kind, now, repo)
        return {**out, "status": "ready", "why": f"{item} is free to claim", "ready": [item]}
    return _blocked_verdict(st, item, b, out, live, others, me)


def _judge(st, cfg, me: str, item: str, phase: str, kind: str, want, repo, lease: str, now: float):
    """The verdict for what the caller waits on: a lease, or an item (or anything)."""
    if not lease:
        return _judge_wait(st, cfg, me, item, phase, kind, want, repo, now=now)
    if lease == me:
        return {
            "status": "hopeless",
            "why": f"{lease} is you: waiting on your own leases never ends. Release them instead.",
            "waiting_on": [],
            "ready": [],
            "blocked": [],
        }
    live = st.active_leases(now, cfg.lease.grace_s)
    v = _judge_lease(st, cfg, lease, {i: lz for i, lz in live.items() if lz.holder != me})
    if v["status"] == "ready" and (mine := live.get(lease)) is not None and mine.holder == me:
        return {
            "status": "hopeless",
            "why": f"{lease} is an item you hold: waiting for its holder means waiting on "
            "yourself, which never ends. Release it instead.",
            "waiting_on": [],
            "ready": [],
            "blocked": [],
        }
    if v["status"] == "ready" and repo is not None:
        # Ready means no LIVE lease covers it; an expired lease's branch may still hold
        # unmerged commits to it, and handing the file over says so (B-expired-lease-glob-handover).
        targets = [lease]
        if (it := st.items.get(lease)) is not None:
            targets = list(
                dict.fromkeys([*it.globs, *(it.lease.globs if it.lease is not None else [])])
            )
        v["expired"] = EO.expired_overlaps(repo, cfg, st, targets, me=me, now=now)
    return v


def _judge_lease(st, cfg, target: str, others: dict[str, Any]) -> dict[str, Any]:
    """`_judge_wait` for a LEASE: ``target`` is an agent id, an item id (ready once its holder
    releases), or a path/glob (ready once no other agent's live lease covers it, as `claim`
    judges cover: a shared glob overlaps nothing). Live holder/glob matches keep their original
    precedence when namespaces collide. Ready names the target: nothing here is claimed."""
    out: dict[str, Any] = {"why": "", "waiting_on": [], "ready": [], "blocked": []}
    unfinished = {i: lz for i, lz in others.items() if not st.items[i].terminal}
    by_holder = {i: lz for i, lz in unfinished.items() if lz.holder == target}
    shared = shared_globs(cfg)
    held = by_holder or {
        i: lz for i, lz in unfinished.items() if conflicts([target], lz.globs, shared)
    }
    if held:
        return {
            **out,
            "status": "blocked",
            "waiting_on": sorted(held),
            "why": f"{target} is held: "
            + ", ".join(f"{i} ({lz.holder})" for i, lz in held.items()),
        }
    if target in st.items:
        lz = unfinished.get(target)
        if lz is not None:
            return {
                **out,
                "status": "blocked",
                "waiting_on": [target],
                "why": f"{target} is held by {lz.holder}",
            }
        return {
            **out,
            "status": "ready",
            "ready": [target],
            "why": f"no live lease holds item {target}",
        }
    return {**out, "status": "ready", "ready": [target], "why": f"no live lease holds {target}"}


def _stuck_text(stuck, interrupted: list[str]) -> str:
    """What each unclearable blocker needs a person for. An interrupted item (its lease expired
    or its agent left) is in flight, not blocked, and no release brings it back."""
    return "; ".join(
        [f"{b.item}: {b.reason} — {b.detail}" for b in stuck]
        + [f"{note} (its lease expired or its agent left)" for note in interrupted]
    )


def _ending(blocked, held, kept, me: str) -> list[str]:
    """The items that wait only for a gate or review that still runs, which ends by itself: free
    ones, and the caller's own whose lapsed lease only that run keeps (``kept`` over ``held``)."""
    mine = [i for i, lz in kept.items() if i not in held and lz.holder == me]
    return [b.item for b in blocked if b.detail == STILL_RUNS] + mine


def _all_stuck(st, p, others) -> list | None:
    """The blockers, when there are some (or interrupted items) and each needs a person; else None."""
    by_item = {b.item: b for b in p.blocked}
    clears = any(_clears_on_release(st, b, others, by_item) for b in p.blocked)
    return None if clears or not (p.blocked or p.interrupted) else list(p.blocked)


def _named(blocking: list[str], others, ending: list[str]) -> str:
    """What a wait for anything waits on: who holds it, or that a run of it goes on."""
    held = [f"{i} ({others[i].holder})" for i in blocking]
    return ", ".join(held + [f"{i} ({STILL_RUNS})" for i in ending])


def _judge_any(
    st, cfg, me: str, phase: str, kind: str, now: float, live, repo: Path | None = None
) -> dict[str, Any]:
    """`_judge_wait` for "anything": the same ready set `next` offers."""

    held = live
    if repo is not None:  # a lapsed holder whose gate still runs will let go too
        live = _occupied(repo, st, cfg, now)
    others = {i: lz for i, lz in live.items() if lz.holder != me}
    if repo is None:
        p = plan(st, cfg, kind=kind, phase=phase, now=now, agent=me)
    else:
        # The same offer `next` makes: what is reserved for a waiter in line is not ready,
        # under the limit `next` plans with. The log is read lazily, as `next` reads it,
        # so the rates are re-read here too.
        wlog = EventLog(repo, me, log_cfg=cfg.log)
        p = plan_for(
            repo, wlog, cfg, st, purpose="offer", kind=kind, phase=phase, agent=me, now=now
        )
    out: dict[str, Any] = {
        "why": "",
        "waiting_on": [],
        "ready": [],
        "blocked": [plain(b) for b in p.blocked],
    }
    # Only what `claim` would grant: under `ready_policy = deps_only` the plan offers
    # items another agent's lease or globs still cover.
    refused = [(i, _claim_blocker(st, cfg, i, me, live, now, repo=repo)) for i in p.ready]
    ready = [i.id for i, b in refused if b is None]
    if ready:
        return {**out, "status": "ready", "ready": ready}
    p.blocked.extend(b for _i, b in refused)
    out["blocked"] = [plain(b) for b in p.blocked]
    ending = _ending(p.blocked, held, live, me)
    if not others and not ending:
        return {
            **out,
            "status": "hopeless",
            "why": f"nothing is ready and no other agent holds anything ({p.summary()}), "
            "so no release is coming to wake you. `ddflow next` says what blocks the "
            "queue — it needs someone to act, not to wait.",
        }
    stuck = None if ending else _all_stuck(st, p, others)
    if stuck is not None:
        # Every blocker needs a person: a cycle, an expired lease under "report", an
        # operator's block, a dependency nobody works on. Some other agent holding an
        # unrelated lease does not change that, and sleeping to the deadline only to
        # say "still blocked" hides the one thing to do (B02e99efc75).
        return {
            **out,
            "status": "hopeless",
            "why": "nothing is ready, and nothing blocked clears when another agent "
            "finishes -- each needs someone to act: " + _stuck_text(stuck, p.interrupted),
        }
    blocking = _blocking_leases(st, p.blocked, others)
    return {
        **out,
        "status": "blocked",
        "why": f"nothing is ready ({p.summary()}); waiting on {_named(blocking, others, ending)}",
        "waiting_on": list(dict.fromkeys(blocking + ending)),
    }
