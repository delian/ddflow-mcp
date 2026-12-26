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


def _rows(ctx: Ctx, plan: _Plan, tasks: list[Item]) -> list[dict]:
    """What is left first, what can start before what waits; of the finished work, that whose
    landing is in doubt before the rest."""
    done = [t for t in tasks if t.state == DONE]
    landing = ctx.landing(done) if ctx.landing and done else {}
    rows = [_row(ctx, plan, t, landing) for t in tasks]

    def rank(r: dict) -> tuple[bool, bool, bool]:
        return r["label"] != OPEN, not r.get("can_start"), r["label"].endswith(FOUND)

    return sorted(rows, key=rank)


def _facts(ctx: Ctx, plan: _Plan, tasks: list[Item], rows: list[dict]) -> dict:
    left = [r for r in rows if r["label"] == OPEN]
    waits = dict.fromkeys(w["id"] for r in left for w in r["waits_for"])
    return {
        "counts": dict(Counter(r["label"] for r in rows)),
        "can_start": [r["id"] for r in left if r["can_start"]],
        "blockers_elsewhere": plan.elsewhere(list(waits)),
        "decisions": _decisions(ctx, tasks),
        "open_e2e": [r["id"] for r in left if _E2E.search(f"{r['id']} {r['title']}")],
    }


def _tail(ctx: Ctx, rows: list[dict], facts: dict) -> list[str]:
    done = [r for r in rows if r["state"] == DONE]
    unchecked = sorted({r["why"] for r in done if r["why"]})
    lines = [
        _listed(
            "blockers in other phases",
            facts["blockers_elsewhere"],
            _where,
            ctx.cfg.intake.feature_rows,
        ),
        _listed(
            "decisions they cite",
            facts["decisions"],
            lambda d: f"{d['id']} ({d['title']})",
            ctx.rows,
        ),
        _listed("open end-to-end tests", facts["open_e2e"], str, ctx.rows),
        f"not checked because: {cut('; '.join(unchecked), 2 * ctx.line)}" if unchecked else "",
        LIMIT if done else "",
    ]
    return [line for line in lines if line]


def feature(ctx: Ctx) -> Section:
    phase, others = _phase(ctx)
    if not phase:
        why = f"no phase scores {ctx.floor:g} or more"
        return Section("feature", EMPTY, why, extra={"phase": ""})
    tasks = ctx.st.tasks(phase)
    plan = _Plan(ctx, tasks)
    rows = _rows(ctx, plan, tasks)
    facts = _facts(ctx, plan, tasks, rows)
    shown = rows[: ctx.cfg.intake.feature_rows]
    also = f"; also near: {', '.join(others)} (--phase)" if others else ""
    return Section(
        "feature",
        rows=shown,
        lines=[_line(r) for r in shown],
        left_out=len(rows) - len(shown),
        note=f"phase {phase}: " + ", ".join(f"{n} {k}" for k, n in facts["counts"].items()) + also,
        tail=_tail(ctx, rows, facts),
        share=SHARE,
        knob="[intake].feature_rows",
        extra={"phase": phase, **facts},
    )
