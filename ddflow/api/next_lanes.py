"""`ddflow next --related ITEM | --independent-of ITEM[,ITEM] | --lanes N [--per-lane K]`
(NX-next-lanes): conflict-free lane planning, read only.

This reads the folded state and the scheduler's offer (`plan_for_offer`, the plan `next` acts
on) and hands them to the pure engine `core.schedule.lanes_plan`. It writes NO event: unlike
plain `next` it never auto-promotes and never syncs the forge, so a planning question cannot
change the queue it asks about.

The pool, best first in the optimizer's order: the offered ready items, then the ready items
the offer held back only because they overlap an offered one (they are what a lane plan
co-locates), then -- with ``ignore_cap`` -- the items only the parallelism cap holds back.
Cap-held items are not blocked: without ``ignore_cap`` they are counted under ``held_by_cap``
with the flag that includes them.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..core.defaults import DEFAULT_NEXT_KIND
from ..core.schedule import lanes_plan as LP
from ..core.schedule import with_tags
from ._base import _load
from .lifecycle.planning import plan_for_offer
from .lifecycle.ready import _clean_tags, _unknown_phase, _unknown_tag
from .lifecycle.reservations import _with_running

#: The three modes, in the order a refusal names them.
MODES = ("related", "independent_of", "lanes")


def plan_next(  # noqa: PLR0913 -- each keyword is one `next` filter or one mode argument
    repo: Path,
    *,
    related: str = "",
    independent_of: Sequence[str] = (),
    lanes: int | None = None,
    per_lane: int = 0,
    kind: str = DEFAULT_NEXT_KIND,
    phase: str = "",
    phase_only: bool = False,
    tags: Sequence[str] = (),
    ignore_cap: bool = False,
    full: bool = False,
    agent: str = "",
) -> O.Outcome:
    """Answer exactly one of ``related``, ``independent_of`` or ``lanes`` (exit 1 when none,
    or more than one, is asked, or an id names no item). ``per_lane`` 0 is `[next]
    per_lane`; lists are cut at `[output] max_rows` unless ``full``."""
    given = (bool(related), bool(independent_of), lanes is not None)
    asked = [m for m, v in zip(MODES, given, strict=True) if v]
    if per_lane and lanes is None:
        return O.failed("next", "--per-lane needs --lanes")
    if len(asked) != 1:
        return O.failed(
            "next", "ask exactly one of --related, --independent-of, --lanes", asked=asked
        )
    log, cfg, st = _load(repo, agent)
    tags = _clean_tags(tags)
    targets = [related] if related else [t.strip() for t in independent_of if t.strip()]
    if refused := _refusal(st, phase, tags, targets, lanes, per_lane):
        return refused
    now = CLOCK.wall()
    st = _with_running(repo, st, cfg, now)
    me = cfg.agent.id or log.agent_id
    p = plan_for_offer(
        repo, log, cfg, st, kind=kind, phase=phase, agent=me, now=now,
        phase_only=phase_only, tags=tags,
    )  # fmt: skip
    held, pool = _pool(p, st, ignore_cap)
    limit = 0 if full else cfg.output.max_rows
    live = st.active_leases(now, cfg.lease.grace_s)
    common = {
        "held_by_cap": 0 if ignore_cap else len(held),
        "filter": {"phase": phase, "tag": list(tags), "ignore_cap": ignore_cap},
    }
    if related:
        order, status = _related_pool(p, st, pool, held)
        data = LP.related(st, cfg, related, order, status, limit=limit)
        return _answer("related", data, common, ["rows"])
    if independent_of:
        data = LP.independent_of(st, cfg, targets, pool, live=live, agent=me, limit=limit)
        return _answer("independent_of", data, common, ["rows", "excluded"])
    data = LP.plan_lanes(
        st, cfg, pool, lanes=int(lanes or 0), per_lane=per_lane or cfg.next.per_lane,
        live=live, agent=me, within=_within(st, kind, phase, tags), limit=limit,
    )  # fmt: skip
    return _answer("lanes", data, common, ["excluded", "deferred", "unplaced"])


def _pool(p, st, ignore_cap: bool) -> tuple[list[str], list[str]]:
    """``(held, pool)``: the cap-held ids, and the pool best first -- the offered ready items,
    the ones held back only for overlapping an offered one, the cap-held with ``ignore_cap``."""
    held = [i for i in p.capped if i in st.items]
    pool = [i.id for i in p.ready] + [i for i in p.overlapped if i in st.items]
    return held, pool + (held if ignore_cap else [])


def _within(st, kind: str, phase: str, tags) -> set[str] | None:
    """The items a lane plan may place behind the pool: the call's phase/tag slice of tasks."""
    return {i.id for i in with_tags(st.tasks(phase), tags)} if kind == "task" else None


def _refusal(st, phase: str, tags, targets: list[str], lanes: int | None, per_lane: int):
    """The exit-1 answer for an unknown phase, tag or item, or a bad lane count; else None."""
    if unknown := _unknown_phase(st, phase):
        return O.failed("next", unknown, phase=phase)
    if bad := _unknown_tag(st, tags):
        return O.failed("next", bad, tags=list(tags))
    missing = [t for t in targets if t not in st.items or st.items[t].removed]
    if missing:
        return O.failed("next", f"no such item: {', '.join(missing)}", items=missing)
    if lanes is not None and (lanes < 1 or per_lane < 0):
        return O.failed("next", "--lanes and --per-lane must be whole numbers of one or more")
    return None


def _related_pool(p, st, pool: list[str], held: list[str]) -> tuple[list[str], dict[str, str]]:
    """Every candidate `--related` looks at, ready first, then cap-held, then blocked, with
    each one's status (``ready``, ``held``, ``blocked:<reason>``)."""
    status = dict.fromkeys(pool, "ready")
    status.update(dict.fromkeys((h for h in held if h not in status), "held"))
    rest = [b for b in p.blocked if b.item not in status and b.item in st.items]
    status.update({b.item: f"blocked:{b.reason}" for b in rest})
    order = pool + [h for h in held if h not in pool] + [b.item for b in rest]
    return order, status


def _answer(mode: str, data: dict[str, Any], common: dict[str, Any], lists: list[str]) -> O.Outcome:
    """The answer with its mode, the cap-held count and the narrowing hint when a list was cut
    or cap-held items were left out."""
    cut = [k for k in lists if data.get(f"{k}_total", 0) > len(data.get(k, []))]
    hints = []
    if cut:
        hints.append(
            f"{', '.join(cut)} cut at [output] max_rows: narrow with --phase / --tag, "
            "or --full for every row"
        )
    if common["held_by_cap"]:
        hints.append(
            f"{common['held_by_cap']} ready item(s) held only by the parallelism cap are "
            "left out: --ignore-cap plans them too (a named claim is not capped)"
        )
    return O.ok("next", mode=mode, **data, **common, hint="; ".join(hints))
