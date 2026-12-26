"""The `feature` section: the whole of the phase a request matches (PR-feature-evidence).

The other sections rank records by the words they share with the request, so a task of the right
phase that uses other words is missed. This one takes the phase and lists all its tasks: what each
waits for (blockers in other phases too), what can start, the decisions the tasks cite, and what
the repository says about the finished ones. It never calls anything implemented: a commit shows
that something landed, not that it does what was asked.
"""

from __future__ import annotations

import re
from collections import Counter

from ...core.graph import closure, find_cycles
from ...core.progress.tallies import phase_of
from ...core.records import DONE, Item
from ...core.schedule import inherited_deps, plan_blocker
from .. import planlint as LINT
from .context import EMPTY, Ctx, Section, cut
from .landing import FOUND, NOT_CHECKED, Landing

OPEN = "open"
_E2E = re.compile(r"\be2e\b|\bend[- ]to[- ]end\b", re.IGNORECASE)
LIMIT = "a commit shows that something landed; it does not prove that it works as asked"
#: This section is the answer to "is it done, what is left": when the text is over its budget it
#: gives up one line where the others give up one of this many.
SHARE = 8


def _phase(ctx: Ctx) -> tuple[str, list[str]]:
    """(the phase the request matches, the next best ones): by the summed score of the open items
    under each; of the finished ones only when no open one matches."""
    if ctx.phase:
        return ctx.phase, []
    for hits in (ctx.open_hits, ctx.done_hits):
        total: Counter[str] = Counter()
        for it, score in hits:
            if phase := phase_of(ctx.st, it.id):
                total[phase] += score
        if total:
            first, *others = [p for p, _s in sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))]
            return first, others[:2]
    return "", []


class _Plan:
    """What the plan says about the open tasks of one phase."""

    def __init__(self, ctx: Ctx, tasks: list[Item]) -> None:
        self.ctx = ctx
        self.mine = {t.id for t in tasks}
        self.cycles = find_cycles(ctx.st.live_by_id())
        self.in_cycle = {n for c in self.cycles for n in c}
        self.live = ctx.st.active_leases(ctx.now, ctx.cfg.lease.grace_s)

    def where(self, iid: str) -> dict:
        it = self.ctx.st.items.get(iid)
        if it is None or it.removed:
            return {"id": iid, "state": "not in the queue", "phase": ""}
        return {"id": iid, "state": it.state, "phase": phase_of(self.ctx.st, iid)}

    def blocked(self, it: Item):
        return plan_blocker(
            self.ctx.st, self.ctx.cfg, it,
            in_cycle=self.in_cycle, cycles=self.cycles, now=self.ctx.now, live=self.live,
        )  # fmt: skip

    def elsewhere(self, waits: list[str]) -> list[dict]:
        """The unfinished items outside the phase that hold it up, nearest first."""
        st = self.ctx.st

        def unmet(iid: str) -> list[str]:
            it = st.items.get(iid)
            if it is None or it.terminal:
                return []
            needs = [d for _owner, d in inherited_deps(st, it, self.ctx.cfg)]
            return [d for d in needs if d not in st.items or not st.items[d].terminal]

        found = dict.fromkeys(i for w in waits for i in (w, *closure(w, unmet)))
        return [self.where(i) for i in found if i not in self.mine]


def _row(ctx: Ctx, plan: _Plan, it: Item, landing: dict[str, Landing]) -> dict:
    row = {"id": it.id, "state": it.state, "label": OPEN, "title": cut(it.title, ctx.line)}
    if it.state == DONE:
        got = landing.get(it.id) or Landing(NOT_CHECKED, why="git was not asked")
        return row | {
            "label": f"recorded done, {got.label}",
            "commit": got.commit,
            "paths": got.paths,
            "missing": got.missing[: ctx.rows],
            "why": got.why,
        }
    if it.terminal:
        return row | {"label": it.state}
    blocked = plan.blocked(it)
    holder = ctx.held_by(it)
    waits = [plan.where(b) for b in blocked.waiting_on] if blocked else []
    return row | {
        "holder": holder,
        "waits_for": waits,
        "why": blocked.detail if blocked and not waits else "",
        "can_start": not blocked and not holder,
    }


def _where(w: dict) -> str:
    return f"{w['id']} ({w['state']}{', ' + w['phase'] if w['phase'] else ''})"


def _line(r: dict) -> str:
    head = f"{r['id']} {'can start' if r.get('can_start') else r['label']}"
    if r.get("holder"):
        head += f", claimed by {r['holder']}"
    if r.get("waits_for"):
        head += f", waits for {', '.join(map(_where, r['waits_for']))}"
    elif r.get("why"):
        head += f": {cut(r['why'], 90)}"
    if r.get("commit") and r["label"].endswith(FOUND):
        return f"{head} {r['commit'][:10]}, {r['paths']} file(s)"
    if r.get("missing"):
        head += f": {', '.join(r['missing'])}"
    return f"{head}: {r['title']}" if r["label"] == OPEN else head


def _decisions(ctx: Ctx, tasks: list[Item]) -> list[dict]:
    """The decisions the tasks name, the most cited first."""
    known, cited = ctx.st.decisions, Counter()
    for it in tasks:
        cited.update({t for t in LINT._ID_TOKEN.findall(f"{it.title} {it.body}") if t in known})
    return [
        {"id": d, "cited_by": n, "title": cut(known[d].title, ctx.line)}
        for d, n in sorted(cited.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _listed(what: str, found: list, say, cap: int) -> str:
    if not found:
        return ""
    more = f"; left out: {len(found) - cap}" if len(found) > cap else ""
    return f"{what}: {', '.join(map(say, found[:cap]))}{more}"


def feature(ctx: Ctx) -> Section:
    phase, others = _phase(ctx)
    if not phase:
        return Section(
            "feature", EMPTY, f"no phase scores {ctx.floor:g} or more", extra={"phase": ""}
        )
    tasks = ctx.st.tasks(phase)
    done = [t for t in tasks if t.state == DONE]
    plan = _Plan(ctx, tasks)
    landing = ctx.landing(done) if ctx.landing and done else {}
    rows = [_row(ctx, plan, t, landing) for t in tasks]
    start = [r["id"] for r in rows if r.get("can_start")]
    # What is left comes first, what can start before what waits; finished work whose landing is
    # in doubt before the rest.
    rank = {
        r["id"]: (r["label"] != OPEN, r["id"] not in start, r["label"].endswith(FOUND))
        for r in rows
    }
    rows.sort(key=lambda r: rank[r["id"]])
    waits = list(dict.fromkeys(w["id"] for r in rows for w in r.get("waits_for", ())))
    away, cited = plan.elsewhere(waits), _decisions(ctx, tasks)
    e2e = [r["id"] for r in rows if r["label"] == OPEN and _E2E.search(f"{r['id']} {r['title']}")]
    cap = ctx.cfg.intake.feature_rows
    counts = Counter(r["label"] for r in rows)
    unchecked = sorted({r["why"] for r in rows if r["label"].endswith(NOT_CHECKED) and r["why"]})
    tail = [
        _listed("blockers in other phases", away, _where, cap),
        _listed("decisions they cite", cited, lambda d: f"{d['id']} ({d['title']})", ctx.rows),
        _listed("open end-to-end tests", e2e, str, ctx.rows),
    ]
    if unchecked:
        tail.append(f"not checked because: {cut('; '.join(unchecked), 2 * ctx.line)}")
    if done:
        tail.append(LIMIT)
    also = f"; also near: {', '.join(others)} (--phase)" if others else ""
    return Section(
        "feature",
        rows=rows[:cap],
        lines=[_line(r) for r in rows[:cap]],
        left_out=len(rows) - len(rows[:cap]),
        note=f"phase {phase}: " + ", ".join(f"{n} {k}" for k, n in counts.items()) + also,
        tail=[t for t in tail if t],
        share=SHARE,
        knob="[intake].feature_rows",
        extra={
            "phase": phase,
            "counts": dict(counts),
            "can_start": start,
            "blockers_elsewhere": away,
            "decisions": cited,
            "open_e2e": e2e,
        },
    )
