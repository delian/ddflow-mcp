"""One injection path for guidance (D-unify, B-uni-guidance-inject).

Rules and decisions reach an agent through four doors: the brief, the claim, the
review-gate prompts and the other gate prompts. Each was going to grow its own selection,
its own budget and its own idea of what to cite. This is the one path they share:

1. **Select.** The live guidance among the project's rules (the definitions in the log) and
   decisions that governs the work (`resolve`): the item's files, the gate, the item's tags.
2. **Rank.** Pinned first, then what applies to all work (scope ``always``), then by how hard
   it binds (block, warn, advisory), how specific its scope is (a gate, then files, then a
   category) and its priority; ties by id.
3. **Pack.** PINNED guidance -- an always-scope rule that BLOCKS -- is
   never trimmed, whatever the budget, and does not spend it; nor do the reserved rules. (Merely
   naming no files is not a pin: a project with a dozen such decisions would get a page of them
   at every claim.) The budget is the REST's, which goes through the context pack
   (`services.contextpack.pack`): duplicates folded by text, cut in rank order, every kept hit
   cited by ``kind:id``. If that leaves out every scoped decision or every scoped rule, the best
   one is quoted anyway (B86f685aa08: no governing category is starved).
4. **Fence.** Every body is somebody's words and travels inside the provenance fence
   (`core.provenance`), with who recorded it and whether to trust it, after the one line that
   says fenced text is data.

A review gate's block adds the instruction to VERIFY the change against each item and to cite
its id in a finding; every other door cites it for the reader to look up. Pure but for
reading the log's state and the files it is handed.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ...core import provenance as PV
from ...core import textsim
from ...core.budget import Budget
from ...core.model import State
from ...core.schedule import shared_globs
from ...core.textcut import clip
from ..contextpack import Candidate, pack
from ..doctypes.guidance import records as doctype_records
from . import deffields as DF
from .kinds import DECISION, RULE, decision_record
from .record import GuidanceRecord
from .resolve import ALWAYS, CATEGORY, GATE, GLOBS, Applies, resolve

#: The order guidance binds in: a failing check, a warning, advice.
ENFORCEMENT_RANK = {"block": 0, "warn": 1, "advisory": 2}
#: The most specific scope first: guidance written for THIS gate or THESE files before the
#: project-wide kind.
SPECIFICITY = {GATE: 0, GLOBS: 1, CATEGORY: 2, ALWAYS: 3}
#: How much of one unpinned body is quoted; the whole of it is a lookup away.
BODY_CHARS = 600
#: What the share of the brief's budget a gate or review door may use is (the decisions' own).
DOOR_SHARE = 0.25
#: How many cut-out ids the closing line names; the rest are counted.
NAMED = 6

VERIFY = (
    "Verify the change complies with each item below. For one it violates, report a finding "
    "that cites its id in brackets, e.g. [D-example]; a `block` item is a defect, a `warn` "
    "item a risk, an `advisory` one a suggestion."
)
CITE = "Cite an item's id when you rely on it."


def always(rec: GuidanceRecord) -> bool:
    """Guidance that applies to all work (no files, category or gate): it ranks ahead of
    guidance scoped to something, but is not for that reason immune to the budget."""
    return rec.scope.always


def pinned(rec: GuidanceRecord) -> bool:
    """Guidance handed over whole, whatever the budget: an always-scope record that BLOCKS.
    A project with a dozen decisions that merely name no files must not get a page of them
    at every claim (Bf7879835fd): those are ranked first and spend the budget like the
    rest. A way to pin a decision explicitly is B-dec-pinned's, and extends this function."""
    return always(rec) and rec.enforcement == "block"


def rank_key(a: Applies) -> tuple:
    """Sort key, best first: pinned, applies to all work, enforcement, scope specificity,
    priority, then id."""
    rec = a.record
    return (
        not pinned(rec),
        not always(rec),
        ENFORCEMENT_RANK.get(rec.enforcement, len(ENFORCEMENT_RANK)),
        SPECIFICITY.get(a.reason, len(SPECIFICITY)),
        -rec.priority,
        rec.id,
    )


def origin_of(rec: GuidanceRecord) -> PV.Origin:
    """Who wrote ``rec``, for its fence: as `provenance.decision_origin` reads a decision."""
    by = str(rec.provenance.get("by", ""))
    decided_by = str(rec.ext.get("decided_by", ""))
    if "imported" in rec.tags:
        return PV.Origin(PV.IMPORTED, by, ", ".join(rec.sources))
    if decided_by.strip().lower() == PV.OPERATOR:
        return PV.Origin(PV.OPERATOR, by)
    return PV.Origin(PV.AGENT, by or (decided_by if decided_by != PV.AGENT else ""))


def live_rules(state: State) -> list[GuidanceRecord]:
    """The live project rules (definitions in the log), in id order, each with its author."""
    rules = []
    for d in sorted(state.defs.values(), key=lambda d: d.id):
        if d.kind == RULE.kind and d.live:
            rec = DF.from_fields(d.id, d.fields, d.provenance, RULE)
            rec.provenance = {**rec.provenance, "by": d.by}
            rules.append(rec)
    return rules


def collect(state: State) -> list[GuidanceRecord]:
    """Every record the log holds that could govern work: the live rules (definitions) and
    every decision, in id order within a kind."""
    decisions = [decision_record(d) for d in sorted(state.decisions.values(), key=lambda d: d.id)]
    return live_rules(state) + decisions


@dataclass(frozen=True)
class Injection:
    """What the path hands over: everything that governs, what the text carries, what the
    budget left out."""

    #: Every item that governs, ranked.
    applied: tuple[Applies, ...] = ()
    #: The items the text carries, in order.
    shown: tuple[Applies, ...] = ()
    #: Ids the budget left out (never a pinned one) and the count of repeats folded away.
    trimmed: tuple[str, ...] = ()
    duplicates: int = 0
    text: str = ""
    #: The closing "N more cut to the budget" line, when there is one (it is also in ``text``).
    cut: str = ""

    @property
    def cited(self) -> tuple[str, ...]:
        return tuple(f"{a.record.kind}:{a.record.id}" for a in self.shown)

    @property
    def pinned(self) -> tuple[str, ...]:
        return tuple(a.record.id for a in self.shown if pinned(a.record))

    def records(self, kind: str) -> list[GuidanceRecord]:
        """The shown records of one kind, in rank order."""
        return [a.record for a in self.shown if a.record.kind == kind]


def _line(a: Applies, *, cap: int | None) -> str:
    rec = a.record
    body = f"{rec.title}: {rec.body}".strip(": ") if rec.title else rec.body
    if cap is not None:
        body = clip(body, cap, marker=" …", boundary="word")
    tags = [rec.kind, rec.enforcement] + (["pinned"] if pinned(rec) else [])
    fenced = PV.fence(rec.kind, rec.id, body, origin_of(rec))
    return f"- [{rec.id}] ({', '.join(tags)}) {fenced}"


def _candidate(a: Applies) -> Candidate:
    rec = a.record
    line = _line(a, cap=BODY_CHARS)
    return Candidate(
        source=rec.kind,
        id=rec.id,
        row={},
        hit={"id": rec.id, "kind": rec.kind, "headline": "", "body": line},
        head=rec.title,
        body=rec.body,
    )


def inject(
    records: Iterable[GuidanceRecord],
    *,
    globs: Sequence[str] = (),
    gate: str = "",
    categories: Iterable[str] = (),
    shared: list[str] | None = None,
    budget: Budget | None = None,
    verify: bool = False,
    heading: str = "## Guidance that governs this work",
    reserve_rules: int = 0,
) -> Injection:
    """Select, rank, pack and fence the guidance that governs work on ``globs`` at ``gate``.

    ``budget`` (None: no bound) bounds the guidance that is neither pinned nor a reserved rule;
    those two have their own ceilings (pinned: whole; reserved: ``reserve_rules`` quotes of
    BODY_CHARS) and take nothing from it. Beyond it, the best decision (file-, gate- or
    category-scoped if one governs) and the best scoped rule are added when it holds none: they
    never displace what it does hold. ``verify`` is for a review gate: its block tells the reviewer to check the change
    against each item and cite the id. ``reserve_rules`` rules that govern the work (best
    ranked first) are quoted ahead of the rest (B91e1d67c87): advisory, they would rank below
    every warning and never be shown.
    """
    applied = sorted(
        resolve(records, globs=globs, gate=gate, categories=categories, shared=shared),
        key=rank_key,
    )
    if not applied:
        return Injection()
    head = [a for a in applied if pinned(a.record)]
    lines = [_line(a, cap=None) for a in head]
    rest = [a for a in applied if not pinned(a.record)]
    held = [a for a in rest if a.record.kind == RULE.kind][: max(0, reserve_rules)]
    lines += [_line(a, cap=BODY_CHARS) for a in held]
    rest = [a for a in rest if a not in held]
    fitted, trimmed, duplicates = _fit(rest, budget, held)
    lines += [_line(a, cap=BODY_CHARS) for a in fitted]
    kept = held + fitted
    cut = _cut_line(trimmed) if trimmed else ""
    if cut:
        lines.append(cut)
    intro = [heading, "", f"_{PV.DATA_RULE}_", "", f"_{VERIFY if verify else CITE}_", ""]
    return Injection(
        applied=tuple(applied),
        shown=tuple(head + kept),
        trimmed=tuple(trimmed),
        duplicates=duplicates,
        text="\n".join(intro + lines) + "\n",
        cut=cut,
    )


def _digest(a: Applies) -> str:
    return textsim.digest(a.record.title, a.record.body)


def _floors(rest: list[Applies], have: list[Applies]) -> list[Applies]:
    """What is quoted whatever the budget, so that no governing category is starved
    (B86f685aa08): the best-ranked scoped decision (else the best decision) when ``have``
    carries no such one, and likewise the best-ranked scoped rule."""

    def scoped(items: list[Applies], kind: str) -> list[Applies]:
        return [a for a in items if a.record.kind == kind and not always(a.record)]

    decisions = scoped(rest, DECISION.kind) or [a for a in rest if a.record.kind == DECISION.kind]
    out = []
    if decisions and not any(
        a.record.kind == DECISION.kind and (not always(a.record) or always(decisions[0].record))
        for a in have
    ):
        out.append(decisions[0])
    if not scoped(have, RULE.kind):
        out += scoped(rest, RULE.kind)[:1]
    return out


def _fit(
    rest: list[Applies], budget: Budget | None, held: list[Applies]
) -> tuple[list[Applies], list[str], int]:
    """The items of ``rest`` (neither pinned nor reserved) to quote (all, with no budget): what
    the budget holds in rank order, plus the floors it did not: (kept in rank order, ids cut,
    repeats folded away)."""
    if budget is None or not rest:
        return list(rest), [], 0
    taken: set[str] = set()
    duplicates = 0
    if budget.limit > 0:
        got = pack({"guidance": [_candidate(a) for a in rest]}, budget)
        taken = {c.id for c in got.kept.get("guidance", [])}
        duplicates = got.duplicates
    have = held + [a for a in rest if a.record.id in taken]
    # `pack` folds a repeat by not keeping it; a repeat is not "cut to the budget".
    seen = {_digest(a) for a in rest if a.record.id in taken}
    floors = _floors(rest, have)
    # a floor `pack` had folded is quoted after all, so it no longer counts as folded
    duplicates -= sum(_digest(a) in seen for a in floors)
    taken |= {a.record.id for a in floors}
    kept = [a for a in rest if a.record.id in taken]
    seen |= {_digest(a) for a in floors}
    cut = [a.record.id for a in rest if a.record.id not in taken and _digest(a) not in seen]
    return kept, cut, duplicates


def _cut_line(trimmed: list[str]) -> str:
    """The closing line that names what the budget left out."""
    more = f" and {len(trimmed) - NAMED} more" if len(trimmed) > NAMED else ""
    return (
        f"- _{len(trimmed)} more cut to the budget: {', '.join(trimmed[:NAMED])}{more}; "
        "`ddflow decision applicable <item>` / `ddflow rule list` have the rest._"
    )


def _document_types(cfg) -> list[GuidanceRecord]:
    """The guidance the project's document types carry (B-dt-rules): scoped to a type's
    documents, so it governs an item whose files overlap one."""
    return doctype_records(getattr(cfg, "root", None))


def for_work(
    cfg,
    state: State,
    globs: Sequence[str],
    tags: Iterable[str] = (),
    *,
    gate: str = "",
    budget: Budget | None = None,
    verify: bool = False,
    heading: str = "## Guidance that governs this work",
    reserve_rules: int | None = None,
) -> Injection:
    """`inject` over everything the log holds and the project's document types say, for work
    on ``globs`` (tagged ``tags``)."""
    return inject(
        [*collect(state), *_document_types(cfg)],
        globs=list(globs),
        gate=gate,
        categories=list(tags),
        shared=shared_globs(cfg),
        budget=budget,
        verify=verify,
        heading=heading,
        reserve_rules=cfg.session.claim_rules_reserved if reserve_rules is None else reserve_rules,
    )


def for_item(cfg, state: State, item: str, **kwargs) -> Injection:
    """`for_work` for one queue item: its files and tags (nothing for an unknown item)."""
    it = state.items.get(item)
    if it is None or it.removed:
        return Injection()
    return for_work(cfg, state, it.globs, it.tags, **kwargs)


def door_budget(cfg) -> Budget:
    """What a gate or review door may spend on unpinned guidance: the decisions' share of
    the brief's budget."""
    return Budget(int(cfg.session.brief_max_tokens * DOOR_SHARE), "tokens")
