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
from ...core.records import DONE, REVIEW, Item
from ...core.schedule import inherited_deps, interrupted, item_blocker
from .. import planlint as LINT
from .context import EMPTY, Ctx, Section, cut
from .landing import FOUND, NOT_CHECKED, Landing

OPEN = "open"
_E2E = re.compile(r"\be2e\b|\bend[- ]to[- ]end\b", re.IGNORECASE)
READY = "can start: free lanes are not checked (`ddflow next`)"
LIMIT = "a commit shows that something landed; it does not prove that it works as asked"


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

    def held_up(self, it: Item) -> tuple[list[str], str]:
        """(the unfinished work ``it`` waits for, any other reason it cannot start): the
        scheduler's own rules, so this never offers what `next` would not."""
        if it.state == REVIEW:
            return [], "waits for its review"
        if it.merged_sha:
            return [], "merged, not completed"
        if it.id in self.live:
            return [], ""
        blocked = item_blocker(
            self.ctx.st, self.ctx.cfg, it, self.live,
            agent="", now=self.ctx.now, in_cycle=self.in_cycle, cycles=self.cycles,
        )  # fmt: skip
        if blocked is not None:
            waits = blocked.waiting_on if blocked.reason in ("deps", "umbrella") else []
            return waits, "" if waits else blocked.detail
        return [], interrupted(self.ctx.st, it, self.live)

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
            "paths": len(got.paths),
            "files": got.paths[: ctx.rows],
            "missing": got.missing[: ctx.rows],
            "why": got.why,
        }
    if it.terminal:
        return row | {"label": it.state}
    waits, why = plan.held_up(it)
    holder = ctx.held_by(it)
    return row | {
        "holder": holder,
        "waits_for": [plan.where(w) for w in waits],
        "why": why,
        "can_start": not (holder or waits or why),
    }


def _where(w: dict) -> str:
    return f"{w['id']} ({w['state']}{', ' + w['phase'] if w['phase'] else ''})"


def _shown(path: str) -> str:
    """A file's name on one line: git allows any character in it, a terminal does not."""
    return path if path.isprintable() else ascii(path)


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
        head += f": {', '.join(map(_shown, r['missing']))}"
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
        "open_e2e": [t.id for t in tasks if not t.terminal and _E2E.search(f"{t.id} {t.title}")],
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
        READY if facts["can_start"] else "",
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
        share=ctx.cfg.intake.feature_share,
        knob="[intake].feature_rows",
        extra={"phase": phase, **facts},
    )
