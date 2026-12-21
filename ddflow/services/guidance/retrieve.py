"""ONE budgeted retrieval over what the project remembers about a piece of work.

Rules and decisions reached an agent through `guidance.inject`; lessons through a BM25 search
on the task text (top 4 in the brief, never at claim, never in a gate prompt); memories and
research notes through no door at all. This is the one call the doors share (MEM-retrieval-api):

1. **Guidance first.** Rules and decisions go through `inject` unchanged -- wrapped, not
   forked: the pinned set is never trimmed, the rest is ranked and cut to a share of the budget.
2. **Then the rest, ranked.** Lessons, memories and research notes that bear on the work: a
   FILE match first (the lesson's globs overlap the item's), then a TAG match, then the text
   score (`services.similar`, the engine recall and the duplicate check share) at or above
   `[cadence].recall_recheck_floor`. Deterministic matches never depend on a score; the score
   only ranks what has no structural link. Anything the session already saw is skipped.
3. **Drop to fit, say so.** Guidance can take at most its share of the budget from these,
   however long its pinned text is, and the best record of each kind is carried even when it
   does not fit (B86f685aa08). The rest of what does not fit is dropped lowest-ranked
   first, and the block ALWAYS ends with a `left out:` line naming what was dropped (or that
   nothing was), so nothing is silently hidden.
4. **Index-first.** Each line is `[id] (kind, why it applies)` and a fenced one-line text;
   the whole record is one `ddflow show <id>` away. Every body is somebody's words and keeps
   its provenance fence.

Pure over the folded state: no store, no log, no clock.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from ...core import corrections as CORR
from ...core import provenance as PV
from ...core.budget import Budget, approx_tokens
from ...core.model import State
from ...core.plain import plain
from ...core.schedule import conflicts, shared_globs
from ...infra.store import similar_records
from .. import lesson_snippet as LS
from .. import similar as sim
from . import inject as GI

#: The share of the budget guidance may spend before the rest is ranked into what is left.
GUIDANCE_SHARE = 0.6
#: How many ids the left-out line names; the rest are counted.
NAMED = 8
#: The kinds this adds beside guidance, in the order they are offered.
KINDS = ("lesson", "memory", "research")
FILE, TAG, TEXT = "files", "tags", "text"
ALSO = "_Also bearing on it (index; `ddflow show <id>` has the whole record):_"


@dataclass(frozen=True)
class Hit:
    """One record that bears on the work, and why."""

    kind: str
    id: str
    title: str
    snippet: str
    why: str
    #: Rank key, best first: how the link was made (file, tag, text), then the score.
    rank: tuple
    fence: str
    #: Tokens to open the whole record (`ddflow show <id>`), by the one estimator.
    full: int = 0

    @property
    def cite(self) -> str:
        return f"{self.kind}:{self.id}"

    def line(self) -> str:
        cost = f" ~{self.full} tok" if self.full else ""
        return f"- [{self.id}] ({self.kind}, {self.why}) {self.fence}{cost}"


@dataclass(frozen=True)
class Retrieval:
    """What the call hands over: the block, what it cites and what it left out."""

    text: str = ""
    #: ``kind:id`` of everything the block carries, guidance first, then in rank order.
    shown: tuple[str, ...] = ()
    #: ``kind:id`` of everything that bears on the work but is not in the block, ranked.
    left_out: tuple[str, ...] = ()
    guidance: GI.Injection = field(default_factory=GI.Injection)
    #: Tokens of the shown index lines, and of the full records they stand for (0 without hits).
    index_tok: int = 0
    full_tok: int = 0

    def as_data(self) -> dict:
        return {
            "text": self.text,
            "shown": list(self.shown),
            "left_out": list(self.left_out),
            "cost": {"index": self.index_tok, "full": self.full_tok},
        }


def _link(globs, tags, shared, rec_globs, rec_tags, score: float, floor: float):
    """How ``rec`` bears on the work: (why, rank) or None. Structure first, score last."""
    pairs = conflicts(list(globs), list(rec_globs), shared) if rec_globs and globs else []
    if pairs:
        return f"{FILE}: {pairs[0][1]}", (0, -score)
    both = sorted(set(tags) & set(rec_tags))
    if both:
        return f"{TAG}: {both[0]}", (1, -score)
    if score >= floor:
        return f"{TEXT}: {score:.2f}", (2, -score)
    return None


def _scores(st: State, text: str) -> dict[str, dict[str, float]]:
    """Per kind, the text score of every lesson, memory and research note against ``text``."""
    if not text.strip():
        return {k: {} for k in KINDS}
    records = [r for r in similar_records(st) if r["kind"] in KINDS]
    if not records:
        return {k: {} for k in KINDS}
    index = sim.build(records)
    query = {"title": text, "body": ""}
    return {k: dict(index.query(query, limit=None, kinds=(k,))) for k in KINDS}


def _hits(cfg, st: State, globs, tags, text: str, seen: frozenset[str]) -> list[Hit]:
    floor = cfg.cadence.recall_recheck_floor
    line_chars = cfg.lessons.snippet_chars  # one record is quoted to this many characters
    shared = shared_globs(cfg)
    score = _scores(st, text)
    inbound = _inbound(st)
    out: list[Hit] = []
    for ls in st.lessons.values():
        if not ls.live or ls.id in seen:
            continue
        link = _link(globs, tags, shared, ls.globs, ls.tags, score["lesson"].get(ls.id, 0.0), floor)
        if link:
            snip = LS.snippet({"rule": ls.rule, "why": ls.why, "how": ls.how}, line_chars)
            body = f"**{ls.title}** — {snip}" if snip else f"**{ls.title}**"
            out.append(
                Hit(
                    "lesson",
                    ls.id,
                    ls.title,
                    snip,
                    *link,
                    PV.fence("lesson", ls.id, body, PV.lesson_origin(ls)),
                    full_tokens(st, "lesson", ls, inbound),
                )
            )
    for m in st.memories.values():
        if not m.live or m.id in seen:
            continue
        link = _link(globs, tags, shared, (), m.tags, score["memory"].get(m.id, 0.0), floor)
        if link:
            out.append(
                Hit(
                    "memory",
                    m.id,
                    "",
                    m.text,
                    *link,
                    PV.fence("memory", m.id, m.text[:line_chars], PV.memory_origin(m)),
                    full_tokens(st, "memory", m, inbound),
                )
            )
    for rn in st.research.values():
        if rn.id in seen:
            continue
        link = _link(globs, tags, shared, (), rn.tags, score["research"].get(rn.id, 0.0), floor)
        if link:
            body = f"**{rn.question}** [{rn.verdict}] — {rn.claim}"[:line_chars]
            out.append(
                Hit(
                    "research",
                    rn.id,
                    rn.question,
                    rn.claim,
                    *link,
                    PV.fence("research", rn.id, body, _research_origin(rn)),
                    full_tokens(st, "research", rn, inbound),
                )
            )
    return sorted(out, key=lambda h: (h.rank, KINDS.index(h.kind), h.id))


def _inbound(st: State) -> dict[str, list[dict]]:
    """Target id -> the link entries other records hold on it, once per retrieval."""
    out: dict[str, list[dict]] = {}
    for src, rl in st.links.items():
        for x in rl.links:
            out.setdefault(x["target"], []).append({**x, "record": src})
    return out


def full_tokens(st: State, kind: str, record, inbound: dict[str, list[dict]]) -> int:
    """Tokens to open ``record`` whole, as a show returns it: its plain data plus what the
    log added to it (extensions, links, dismissals, links pointing at it) and its correction
    trail, as JSON. Approximate: a show also summarises each linked record."""
    mine = st.links.get(record.id)
    shown = {
        "record": plain(record),
        "additions": list(mine.extensions) if mine else [],
        "links": list(mine.links) if mine else [],
        "dismissals": list(mine.dismissals) if mine else [],
        "linked_from": inbound.get(record.id, []),
        "corrections": CORR.corrections(st, kind, record.id),
    }
    return approx_tokens(json.dumps(shown, sort_keys=True, default=str, ensure_ascii=False))


def _research_origin(rn) -> PV.Origin:
    """A research note is somebody's words: imported if the importer wrote it, else an agent's."""
    if "imported" in rn.tags:
        return PV.Origin(PV.IMPORTED, getattr(rn, "by", ""), ", ".join(rn.sources))
    return PV.Origin(PV.AGENT, getattr(rn, "by", ""))


def _cost_totals(hits: Sequence[Hit]) -> tuple[int, int]:
    """(tokens of the index lines, tokens of the full records they stand for), shown hits only."""
    return sum(approx_tokens(h.line()) for h in hits), sum(h.full for h in hits)


def _cost_line(index_tok: int, full_tok: int) -> str:
    return f"- _cost: index {index_tok} tok; full bodies {full_tok} tok_"


def _left_line(left: Sequence[str]) -> str:
    if not left:
        return "- _left out: nothing (every item that bears on this work is shown)_"
    more = f" and {len(left) - NAMED} more" if len(left) > NAMED else ""
    names = ", ".join(c.split(":", 1)[1] for c in left[:NAMED])
    return (
        f"- _left out: {len(left)} item(s), ranked: {names}{more}; "
        "`ddflow show <id>` reads one, `ddflow recall` searches_"
    )


def retrieve(
    cfg,
    st: State,
    *,
    globs: Iterable[str] = (),
    tags: Iterable[str] = (),
    text: str = "",
    gate: str = "",
    budget: Budget | None = None,
    seen: frozenset[str] = frozenset(),
    heading: str = "## Guidance that governs this work",
    kinds: frozenset[str] | None = None,
) -> Retrieval:
    """Everything the project remembers that bears on work on ``globs`` (tagged ``tags``,
    described by ``text``) at ``gate``, cut to ``budget`` (None: no bound), with a closing
    `left out:` line. The budget is not a ceiling on the whole block: pinned and reserved
    guidance and the one best record of each category are carried past it (B86f685aa08).
    An explicit ``kinds`` set limits what enters the budget. Return an empty Retrieval
    when no eligible record bears on the work.
    """
    globs, tags = list(globs), list(tags)
    gbudget = Budget(int(budget.limit * GUIDANCE_SHARE), budget.unit) if budget else None
    inj = GI.for_work(cfg, st, globs, tags, gate=gate, budget=gbudget, heading=heading, kinds=kinds)
    hits = _hits(cfg, st, globs, tags, text, seen)
    if kinds is not None:
        hits = [hit for hit in hits if hit.kind in kinds]
    if not inj.applied and not hits:
        return Retrieval()
    block = inj.text.replace(inj.cut + "\n", "") if inj.cut else inj.text
    if not inj.applied:
        block = "\n".join([heading, "", f"_{PV.DATA_RULE}_", ""]) + "\n"
    left = [f"{a.record.kind}:{a.record.id}" for a in inj.applied if a.record.id in inj.trimmed]
    kept, cut = _fit(hits, budget, block, left, gbudget)
    left += [h.cite for h in cut]
    lines = [h.line() for h in kept]
    index_tok, full_tok = _cost_totals(kept)
    out = [block.rstrip("\n")]
    if lines:
        out += ["", ALSO, ""]
        out += lines
        out += [_cost_line(index_tok, full_tok)]
    out += ["", _left_line(left), ""]
    return Retrieval(
        text="\n".join(out),
        shown=(*inj.cited, *(h.cite for h in kept)),
        left_out=tuple(left),
        guidance=inj,
        index_tok=index_tok,
        full_tok=full_tok,
    )


def _fit(
    hits: list[Hit],
    budget: Budget | None,
    block: str,
    left: Sequence[str] = (),
    share: Budget | None = None,
) -> tuple[list[Hit], list[Hit]]:
    """The hits to carry, in rank order, and the rest. The room is what the guidance block and
    the wrapper lines leave of ``budget``; the block counts for no more than ``share``, so text
    that is never trimmed (pinned, reserved, floors) cannot take the hits' part. The best hit of
    each kind is carried whether it fits or not (B86f685aa08); any other must fit, so a smaller
    one behind a large one may still be carried."""
    if budget is None or share is None or not hits:
        return list(hits), []
    wrapper = (
        budget.cost(ALSO)
        + budget.cost(_left_line([*left, *(h.cite for h in hits)]))
        + budget.cost(_cost_line(*_cost_totals(hits)) + "\n")
    )
    room = budget.limit - min(budget.cost(block), share.limit) - wrapper
    best: dict[str, Hit] = {}
    for h in hits:
        best.setdefault(h.kind, h)
    kept = list(best.values())
    room -= sum(budget.cost(h.line() + "\n") for h in kept)
    for h in hits:
        if h in kept:
            continue
        cost = budget.cost(h.line() + "\n")
        if cost <= room:
            kept.append(h)
            room -= cost
    return [h for h in hits if h in kept], [h for h in hits if h not in kept]
