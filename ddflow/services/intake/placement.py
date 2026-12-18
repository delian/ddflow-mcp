"""The two sections that look at the queue AROUND the request: `gaps` and `placement`.

`gaps` is the plan lint (`services/planlint`) with the request's neighbours as its scope;
`placement` proposes where new work would sit -- an existing phase first, a new one only
as a marked proposal -- with the needs, wave, tags and priority that follow from the
neighbours. Both read the folded State only.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter

from ...core.graph import closure
from ...core.progress.tallies import phase_of
from ...core.records import WORK_KINDS
from .. import planlint as LINT
from .. import priority as PRI
from .. import similar as sim
from .. import waves as WV
from ..roadmap_review.snapshot import plain
from .context import Ctx, Section, Unavailable, cut

#: Tags that say where an item sits, not what it is about: never proposed from neighbours.
_POSITIONAL = re.compile(r"(wave|plan):.*|no-deps")
NO_DEPS = "no-deps"
MILESTONE = "unavailable: no milestone records exist"


def intake_state(ctx: Ctx) -> dict:
    """The intake freeze as `phase add` judges it: the mode, the count and the threshold."""
    cfg = ctx.cfg.intake
    open_tasks = sum(1 for t in ctx.st.tasks("") if not t.terminal)
    return {
        "freeze": cfg.freeze,
        "freeze_at": cfg.freeze_at,
        "open_tasks": open_tasks,
        "frozen": cfg.freeze == "enforce" and open_tasks >= cfg.freeze_at,
    }


def _lint_snapshot(ctx: Ctx, scope: list[str]) -> dict:
    """The neighbours, the live items their bodies name, and everything those wait on:
    all the lint's graph walks can reach from the scope, and nothing else of the queue."""
    live = ctx.st.live_by_id()
    seeds = set(scope)
    for iid in scope:
        seeds |= {t for t in LINT._ID_TOKEN.findall(live[iid].body) if t in live}
    keep = set(seeds)
    for iid in seeds:
        keep |= set(closure(iid, lambda n: [d for d in live[n].needs if d in live]))
    limit = ctx.cfg.intake.lint_items
    if len(keep) > limit:
        raise Unavailable(
            f"the neighbours and what they wait on are {len(keep)} items, over "
            f"[intake].lint_items = {limit}: narrow with --phase, or `ddflow plan lint --phase <id>`"
        )
    snap = {iid: plain(live[iid]) for iid in keep}
    # A need that left the queue is in no snapshot: the lint reads it as gone, as it is.
    return snap


def _reads_like(ctx: Ctx, scope: list[str]):
    """The lint's duplicate hunt, by the ADD-TIME policy (`similar.assess`,
    `similar.is_duplicate`) over the pack's own index: which items an add of this
    neighbour would be asked about, with `[dedupe].kinds`, `min_words` and the named and
    related exemptions as an add applies them. None when `[dedupe].on_match` is off: the
    lint skips the check and the section says so."""
    cfg = ctx.cfg
    if cfg.dedupe.on_match == "off":
        return None
    items = ctx.st.items
    own: dict[tuple[str, str], list[str]] = {}
    for i in scope:  # the lint asks by text: equal-text neighbours are EACH assessed
        own.setdefault((items[i].title, items[i].body), []).append(i)

    def similar(title: str, body: str) -> list[str]:
        out: list[str] = []
        for iid in own.get((title, body), ()):
            it = items[iid]
            record = {"id": iid, "kind": it.kind, "title": title, "body": body, "item": it.parent}
            found = sim.assess(ctx.index, record, cfg)
            out += [c.id for c in found.candidates if sim.is_duplicate(c, found, cfg, it.kind)]
        return list(dict.fromkeys(out))

    return similar


def gaps(ctx: Ctx) -> Section:
    intake = intake_state(ctx)
    note = f"intake freeze {intake['freeze']}, {intake['open_tasks']} open task(s) of {intake['freeze_at']}"
    scope = [it.id for it, _s in ctx.neighbours if not it.removed]
    if not scope:
        sec = Section("gaps", "empty", "no open neighbour to lint", note=note)
        sec.extra["intake"] = intake
        return sec
    try:
        snap = _lint_snapshot(ctx, scope)
    except Unavailable as exc:
        return Section("gaps", "unavailable", str(exc), note=note, extra={"intake": intake})
    cfg = ctx.cfg
    hunt = _reads_like(ctx, scope)
    report = LINT.lint(
        snap,
        scope=scope,
        band=lambda iid, tags: PRI.kind_of(cfg, iid, tags),
        band_priority=lambda iid, tags: PRI.band(cfg, iid, tags),
        similar=hunt,
    )
    skipped = sorted({ctx.st.items[i].kind for i in scope} - set(cfg.dedupe.kinds))
    if skipped:  # the lint asks by text alone: a pair with a kind no add checks is not one
        report.findings = [
            f
            for f in report.findings
            if f.kind != "duplicate" or not {ctx.st.items[i].kind for i in f.ids} & set(skipped)
        ]
    if hunt is None:  # said, never a clean result: the check did not run
        note += "; duplicates not checked ([dedupe].on_match is off)"
    elif skipped:  # nor did it run for a kind `[dedupe].kinds` leaves out
        note += f"; duplicates not checked for {', '.join(skipped)} ([dedupe].kinds)"
    sec = ctx.capped(
        "gaps",
        report.findings,
        lambda f: {"kind": f.kind, "ids": list(f.ids), "detail": cut(f.detail, 2 * ctx.line)},
        lambda r: f"{r['kind']} {' '.join(r['ids'])}: {r['detail']}",
        nothing=f"the lint finds nothing on the {len(scope)} neighbour(s)",
    )
    kinds = Counter(f.kind for f in report.findings)
    sec.note = "; ".join(
        x for x in (", ".join(f"{k} {n}" for k, n in sorted(kinds.items())), note) if x
    )
    sec.extra.update(intake=intake, kinds=dict(kinds), linted=len(scope))
    return sec


def _phase_of(ctx: Ctx, it) -> str:
    """The phase ``it`` counts towards (itself, when it is one), when that phase is still
    open: new work is never proposed into a finished or removed phase."""
    node = ctx.st.items.get(phase_of(ctx.st, it.id))
    return node.id if node is not None and not node.terminal and not node.removed else ""


def _phases(ctx: Ctx) -> list[dict]:
    """Existing open phases, by the summed score of the open hits under them."""
    total: Counter[str] = Counter()
    via: dict[str, list[str]] = {}
    for it, score in ctx.open_hits:
        phase = _phase_of(ctx, it)
        if phase:
            total[phase] += score
            via.setdefault(phase, []).append(it.id)
    ranked = sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))
    return [
        {
            "id": pid,
            "existing": True,
            "score": round(score, 2),
            "from": via[pid][: ctx.cfg.intake.why_words],
            "title": cut(ctx.st.items[pid].title, ctx.line),
        }
        for pid, score in ranked
    ]


def _needs(ctx: Ctx) -> list[dict]:
    """Proposed needs: live ids the request NAMES, then neighbours that are in flight."""
    live = ctx.st.live_by_id()
    out = [
        {"id": tok, "why": "named in the request"}
        for tok in dict.fromkeys(LINT._ID_TOKEN.findall(ctx.text))
        if tok in live
        and sim._ID_SHAPE.fullmatch(tok)  # an id, not a word: the engine's own named-id rule
        and not live[tok].terminal
        and live[tok].kind in WORK_KINDS
    ]
    have = {n["id"] for n in out}
    for it, _score in ctx.neighbours:
        holder = ctx.held_by(it)
        if holder and it.id not in have:
            out.append({"id": it.id, "why": f"in flight, held by {holder}"})
    return out


def _wave(ctx: Ctx, needs: list[dict]) -> str:
    """One after the highest wave of the proposed needs; wave 0 with none. "" when a need
    carries no wave stamp: the wave cannot be told, and a guess would look derived."""
    top = -1
    for need in needs:
        stamps = WV.stamped(ctx.st.items[need["id"]].tags)
        if not stamps:
            return ""
        top = max(top, *(int(s.split(":", 1)[1]) for s in stamps))
    return f"wave:{top + 1}"


def _tags(ctx: Ctx, needs: list[dict]) -> tuple[list[str], dict[str, int]]:
    """The neighbours' tags, most used first and cut to the row cap, with how many
    neighbours carry each: the count is shown, and the agent judges what is shared."""
    near = [it for it, _s in ctx.neighbours]
    count = Counter(
        t for it in near for t in dict.fromkeys(it.tags) if not _POSITIONAL.fullmatch(t)
    )
    tags = [t for t, _n in sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))][: ctx.rows]
    return [*tags, *([] if needs else [NO_DEPS])], {t: count[t] for t in tags}


def _priority(ctx: Ctx, phase: str, tags: list[str]) -> dict:
    out = {"band": PRI.band(ctx.cfg, "", tags), "phase_median": None}
    under = [t.priority for t in ctx.st.tasks(phase) if not t.terminal] if phase else []
    if under:
        out["phase_median"] = int(statistics.median(under))
    return out


def placement(ctx: Ctx) -> Section:
    """Where new work for the request would sit. Every value is a PROPOSAL from the
    neighbours; an existing phase comes first, and a new phase is offered only when none
    overlaps, marked as a proposal with the intake-freeze state beside it."""
    phases = _phases(ctx)
    needs = _needs(ctx)
    wave = _wave(ctx, needs)
    tags, carried = _tags(ctx, needs)
    said = [f"{t} ({carried[t]} of {len(ctx.neighbours)})" if t in carried else t for t in tags]
    priority = _priority(ctx, phases[0]["id"] if phases else "", tags)
    new_phase = None
    tail = []
    if not phases:
        new_phase = {"proposal": True, **intake_state(ctx)}
        frozen = "; REFUSED while the freeze is enforced" if new_phase["frozen"] else ""
        tail.append(
            f"phase: no open phase overlaps; a NEW phase is a proposal for the operator "
            f"(intake freeze {new_phase['freeze']}, {new_phase['open_tasks']} open of "
            f"{new_phase['freeze_at']}{frozen})"
        )
    shown, more = needs[: ctx.rows], len(needs) - len(needs[: ctx.rows])
    named = ", ".join(f"{n['id']} ({n['why']})" for n in shown) or "none proposed"
    if more:
        named += f"; left out: {more} (the wave counts them; --rows {len(needs)})"
    median = priority["phase_median"]
    tail += [
        f"needs: {named}",
        f"wave: {wave or 'unknown (a proposed need carries no wave tag)'}; "
        f"tags: {', '.join(said) or 'none'}; priority: band {priority['band']}"
        + (f", phase median {median}" if median is not None else ""),
    ]
    rows = phases[: ctx.rows]
    return Section(
        "placement",
        rows=rows,
        lines=[
            f"phase {r['id']} (existing) {r['score']:.2f} via {', '.join(r['from'])}: {r['title']}"
            for r in rows
        ],
        left_out=len(phases) - len(rows),
        tail=tail,
        extra={
            "phases": rows,
            "new_phase": new_phase,
            "needs": shown,
            "needs_left_out": more,
            "wave": wave,
            "tags": tags,
            "priority": priority,
            "milestone": MILESTONE,
        },
    )
