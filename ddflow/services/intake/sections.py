"""The sections of the request pack, each a pure function of the one `Ctx`.

`BUILDERS` maps a section name of `[intake].sections` to its builder; `pack.build` runs
them in `PACK_SECTIONS` order and turns a builder that raises into an `unavailable`
section carrying the reason. Every section is index-first: an id, where it stands, why
it matched and one line of its title -- `ddflow show <id>` has the record.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from ...config_sections.intake import PACK_SECTIONS
from ...core import clock as CL
from ...core import textsim
from ...core.progress.tallies import phase_of
from .. import waves as WV
from ..guidance import retrieve as RT
from . import feature as FE
from . import placement as PL
from .context import EMPTY, Ctx, Section, Unavailable, cut

DUPLICATE, DEPEND, EXTEND, NEIGHBOUR = "duplicate?", "depend-on?", "extend?", "neighbour"
#: What stays with the agent (the pack names it, so a report can say which were done).
AGENT_PART = (
    ("research", "external research and best practice"),
    ("architecture", "whether an architecture change is warranted, and the alternatives"),
    ("acceptance", "the split into tasks, with acceptance and tests-first lines"),
    ("estimates", "the size of each task"),
    ("decisions", "the judgement on each overlap, and the questions for the operator"),
)


def relation(ctx: Ctx, it, score: float) -> str:
    """What the pack PROPOSES an open item is to the request; the agent decides."""
    dd = ctx.cfg.dedupe
    if score >= dd.ask_threshold:
        return DUPLICATE
    if ctx.held_by(it):
        return DEPEND
    return EXTEND if score >= dd.show_floor else NEIGHBOUR


def _wave(it) -> str:
    return next(iter(WV.stamped(it.tags)), "")


def done(ctx: Ctx) -> Section:
    def row(hit):
        it, score = hit
        return {
            "id": it.id,
            "state": it.state,
            "score": round(score, 2),
            "why": ctx.why(it.title, it.body),
            "title": cut(it.title, ctx.line),
            "landed": len(it.landed_paths),
        }

    def line(r):
        landed = f" landed {r['landed']} path(s)" if r["landed"] else ""
        return (
            f"{r['id']} {r['state']} {r['score']:.2f}{landed} {r['title']} [{', '.join(r['why'])}]"
        )

    return ctx.capped("done", ctx.done_hits, row, line)


def open_(ctx: Ctx) -> Section:
    def row(hit):
        it, score = hit
        return {
            "id": it.id,
            "kind": it.kind,
            "state": it.state,
            "holder": ctx.held_by(it),
            "phase": "" if it.kind == "phase" else phase_of(ctx.st, it.id),
            "wave": _wave(it),
            "score": round(score, 2),
            "relation": relation(ctx, it, score),
            "why": ctx.why(it.title, it.body),
            "title": cut(it.title, ctx.line),
        }

    def line(r):
        state = f"claimed by {r['holder']}" if r["holder"] else r["state"]
        where = " ".join(x for x in (r["phase"], r["wave"]) if x)
        return (
            f"{r['id']} {r['kind']} {state} {where} {r['score']:.2f} {r['relation']} "
            f"{r['title']} [{', '.join(r['why'])}]"
        ).replace("  ", " ")

    return ctx.capped("open", ctx.open_hits, row, line)


def _titles(ctx: Ctx, ret: RT.Retrieval) -> dict[str, tuple[str, str]]:
    """cite -> (title, why it binds) for everything the retrieval shows."""
    st = ctx.st
    out = {
        f"{a.record.kind}:{a.record.id}": (a.record.title, a.record.enforcement)
        for a in ret.guidance.applied
    }
    out.update({f"lesson:{i}": (ls.title, "") for i, ls in st.lessons.items()})
    out.update({f"memory:{i}": (m.text, "") for i, m in st.memories.items()})
    out.update(
        {f"research:{i}": (f"{r.question} [{r.verdict}]", "") for i, r in st.research.items()}
    )
    return out


def guidance(ctx: Ctx) -> Section:
    """Binding rules and decisions first, then lessons, memories and research notes: the
    one retrieval call claim, gate prompts and `recall --item` share, given the neighbours'
    globs in place of an item's. Index-first here: the call's ranked ids, not its text."""
    globs = list(dict.fromkeys(g for it, _s in ctx.neighbours for g in it.globs))
    tags = [ctx.tag] if ctx.tag else []
    ret = RT.retrieve(ctx.cfg, ctx.st, globs=globs, tags=tags, text=ctx.text)
    titles = _titles(ctx, ret)

    def row(cite):
        kind, _, rid = cite.partition(":")
        title, binds = titles.get(cite, ("", ""))
        return {"id": rid, "kind": kind, "binds": binds, "title": cut(title, ctx.line)}

    def line(r):
        binds = f", {r['binds']}" if r["binds"] else ""
        return f"{r['id']} ({r['kind']}{binds}) {r['title']}"

    found = [*ret.shown, *ret.left_out]
    return ctx.capped(
        "guidance",
        found,
        row,
        line,
        nothing="no rule, decision, lesson, memory or note bears on it",
    )


def _absent(ctx: Ctx, name: str, attr: str, what: str) -> Section:
    """A section whose records this project does not have yet: unavailable, with why."""
    records = getattr(ctx.st, attr, None)
    if not records:
        raise Unavailable(f"no {what} records exist")
    ids = sorted(records)
    return ctx.capped(name, ids, lambda i: {"id": i}, lambda r: r["id"])


def direction(ctx: Ctx) -> Section:
    return _absent(ctx, "direction", "goals", "goal or intent")


def milestone(ctx: Ctx) -> Section:
    return _absent(ctx, "milestone", "milestones", "milestone")


def _recent(ctx: Ctx, bug) -> bool:
    """Open, or fixed within `[intake].recent_days` (a date that cannot be read is old)."""
    if bug.open:
        return True
    days = ctx.cfg.intake.recent_days
    fixed = CL.epoch(bug.fixed_at) if days and bug.fixed_at else 0.0
    return bool(fixed) and ctx.now - fixed <= CL.parse_duration(f"{days}d")


def bugs(ctx: Ctx) -> Section:
    """Open and recently fixed bugs on the same text, or filed against a neighbour."""
    st = ctx.st
    near = {it.id for it, _s in ctx.neighbours}
    found = [(st.bugs[i], s) for i, s in ctx.bug_scores]
    if ctx.phase or ctx.tag:
        # --phase and --tag narrow the overlap: a bug is in scope through the item it was
        # filed against, and one filed against nothing is in no phase and carries no tag.
        found = [(b, s) for b, s in found if ctx.in_scope(st.items.get(b.item))]
    have = {b.id for b, _s in found}
    found += [(b, 0.0) for b in st.bugs.values() if b.item in near and b.id not in have]
    found = [(b, s) for b, s in found if _recent(ctx, b)]

    def row(hit):
        bug, score = hit
        head = bug.title or bug.summary
        return {
            "id": bug.id,
            "state": bug.resolution or "open",
            "severity": bug.severity,
            "item": bug.item,
            "score": round(score, 2),
            "why": ctx.why(bug.title, bug.summary) if score else [f"on {bug.item}"],
            "title": cut(head, ctx.line),
        }

    def line(r):
        sev = f" {r['severity']}" if r["severity"] else ""
        return f"{r['id']} {r['state']}{sev} {r['score']:.2f} {r['title']} [{', '.join(r['why'])}]"

    return ctx.capped("bugs", found, row, line, nothing="no open or recently fixed bug on it")


def _dir(glob: str) -> str:
    """The directory a glob or a path writes in: the literal head up to its last `/`
    (`src/pay/*.py` and `src/pay/refund.py` are both `src/pay`), `.` for one with no
    directory part, the path itself when it ends in `/`. A literal directory written
    without the slash cannot be told from a file and reads as its parent."""
    head = glob
    for mark in ("*", "?", "["):
        head = head.split(mark, 1)[0]
    return head.rsplit("/", 1)[0] if "/" in head else "."


def code(ctx: Ctx) -> Section:
    """Where the neighbours write, who holds a live lease there and what is in flight.
    From the log alone (declared globs, landed paths, leases): no git history walk."""
    by: dict[str, dict[str, set[str]]] = {}
    for it, _s in [*ctx.neighbours, *ctx.done_hits]:
        holder = ctx.held_by(it)
        for path in [*it.globs, *it.landed_paths]:
            slot = by.setdefault(_dir(path), {"items": set(), "holders": set(), "in_flight": set()})
            slot["items"].add(it.id)
            if holder:
                slot["holders"].add(holder)
                slot["in_flight"].add(it.id)
    found = sorted(by.items(), key=lambda kv: (-len(kv[1]["items"]), kv[0]))

    def row(pair):
        where, slot = pair
        return {
            "id": where,
            "items": len(slot["items"]),
            "holders": sorted(slot["holders"]),
            "in_flight": sorted(slot["in_flight"]),
        }

    def line(r):
        held = (
            f"; held by {', '.join(r['holders'])} ({', '.join(r['in_flight'])})"
            if r["holders"]
            else ""
        )
        return f"{r['id']} {r['items']} item(s){held}"

    return ctx.capped(
        "code", found, row, line, nothing="the neighbours declare no globs or landed paths"
    )


def ids(ctx: Ctx) -> Section:
    """The id prefixes in use near the request, and one no item uses."""
    near = Counter(it.id.split("-", 1)[0] for it, _s in ctx.item_hits if "-" in it.id)
    used = {i.split("-", 1)[0].upper() for i in ctx.st.items}
    free, size = "", ctx.cfg.intake.prefix_chars
    for tok in dict.fromkeys(textsim.tokens(ctx.text)):
        cand = "".join(c for c in tok if c.isalpha())[:size].upper()
        if len(cand) == size and cand not in used:
            free = cand
            break
    found = sorted(near.items(), key=lambda kv: (-kv[1], kv[0]))
    sec = ctx.capped(
        "ids",
        found,
        lambda kv: {"id": kv[0], "count": kv[1]},
        lambda r: f"{r['id']}- ({r['count']})",
    )
    if sec.status == EMPTY:
        sec.reason = "no id prefix is in use near it"
    sec.extra["free"] = free
    sec.note = f"free prefix {free}-" if free else "no free prefix found in the request's words"
    return sec


def agent_part(ctx: Ctx) -> Section:
    """What the pack did NOT do. A list, not a search: it is never cut by the row cap."""
    n = ctx.cfg.intake.deep_at_tasks
    deep = (
        f"deep pass: only when the operator asks, the plan exceeds {n} tasks or "
        f"proposes a phase; state the expected cost first"
    )
    rows = [{"id": k, "text": v} for k, v in AGENT_PART]
    return Section(
        "agent_part",
        rows=rows,
        note="yours, not done here: " + ", ".join(k for k, _v in AGENT_PART),
        tail=[deep],
        extra={"deep": deep},
    )


BUILDERS: dict[str, Callable[[Ctx], Section]] = {
    "done": done,
    "open": open_,
    "feature": FE.feature,
    "guidance": guidance,
    "direction": direction,
    "bugs": bugs,
    "code": code,
    "gaps": PL.gaps,
    "placement": PL.placement,
    "milestone": milestone,
    "ids": ids,
    "agent_part": agent_part,
}
assert tuple(BUILDERS) == PACK_SECTIONS
