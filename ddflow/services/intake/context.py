"""What every section of the request pack reads, and the shape each one answers in.

One `Ctx` is built per call (`pack.build`): the request, the knobs of this call, and the
ONE similarity index every section ranks from. A section is a function ``Ctx -> Section``;
it never loads, folds or tokenises the corpus itself.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from ...core import textsim
from ...core.model import State
from ...core.records import WORK_KINDS, Item
from ...core.textcut import clip
from ...infra.store import similar_records
from .. import similar as sim

OK, EMPTY, UNAVAILABLE = "ok", "empty", "unavailable"


class Unavailable(Exception):
    """A section that cannot answer: its reason is the message. Never an empty section."""


@dataclass
class Section:
    """One section: index-first rows, what was left out, and the lines that print it."""

    name: str
    status: str = OK
    #: Why it is empty or unavailable.
    reason: str = ""
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: One printed line per row, same order (what the budget drops, lowest-ranked first).
    lines: list[str] = field(default_factory=list)
    #: Rows that matched and are not shown.
    left_out: int = 0
    #: A few words after the counts in the heading line.
    note: str = ""
    #: Lines that are not rows (a placement proposal); cut whole, last, by the budget.
    tail: list[str] = field(default_factory=list)
    #: How many lines it keeps for one of another section's when the text is over its budget.
    share: int = 1
    #: The setting that caps its rows, when that is not `--rows`.
    knob: str = ""
    #: Section-specific fields of the JSON form.
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "reason": self.reason,
            "rows": self.rows,
            "left_out": self.left_out,
            **self.extra,
        }


def cut(text: str, limit: int) -> str:
    """``text`` on one line, at most ``limit`` characters."""
    flat = " ".join(str(text).split())
    if limit > 1:
        return clip(flat, limit, keep=limit - 1, marker="…")
    return clip(flat, max(0, limit))


@dataclass
class Ctx:
    cfg: Any
    st: State
    text: str
    now: float
    #: This call's values of `[intake].section_rows`, `relevance_floor` and `line_chars`.
    rows: int
    floor: float
    line: int
    #: Narrow the overlap to items under this phase / carrying this tag ("" = no filter).
    phase: str = ""
    tag: str = ""
    #: Finished items -> what the repository says of their commits; None: git is not asked.
    landing: Callable[[list[Item]], dict[str, Any]] | None = None

    @cached_property
    def _records(self) -> tuple[list[dict], list[dict]]:
        """(item records, bug records) as the similarity engine reads them. Kept apart:
        an item and a bug may share an id, and one index keyed by bare id would hand
        one of them the other's score."""
        items, bugs = self.st.items, self.st.bugs
        mine: list[dict] = []
        theirs: list[dict] = []
        for r in similar_records(self.st):
            if r["kind"] == "bug":
                if r["id"] in bugs:
                    theirs.append(r)
            elif r["id"] in items and items[r["id"]].kind == r["kind"]:
                mine.append(r)
        return mine, theirs

    @cached_property
    def index(self) -> sim.Index:
        """The items, tokenised ONCE for every section. Lessons, memories, research notes
        and decisions are the retrieval call's (`guidance`), which ranks its own."""
        return sim.build(self._records[0])

    @cached_property
    def bug_index(self) -> sim.Index:
        """The bugs, tokenised once."""
        return sim.build(self._records[1])

    def _at_floor(self, index: sim.Index) -> list[tuple[str, float]]:
        hits = index.query({"title": self.text, "body": ""})
        return [(i, s) for i, s in hits if s >= self.floor]

    @cached_property
    def bug_scores(self) -> list[tuple[str, float]]:
        """(bug id, score) of every bug at or above the floor, best first."""
        return self._at_floor(self.bug_index)

    def in_scope(self, it: Item | None) -> bool:
        """Is ``it`` inside this call's `--phase` and `--tag` (a missing or removed item is not)."""
        if it is None or it.removed or (self.tag and self.tag not in it.tags):
            return False
        return not self.phase or it.id == self.phase or self.phase in self.above(it)

    def above(self, it: Item) -> list[str]:
        """The ids of ``it``'s ancestor chain, nearest first."""
        return [up.id for up in self.st.ancestors(it.id)]

    @cached_property
    def item_hits(self) -> list[tuple[Item, float]]:
        """(item, score) of every item at or above the floor and inside the call's scope."""
        items = self.st.items
        return [(items[i], s) for i, s in self._at_floor(self.index) if self.in_scope(items[i])]

    @cached_property
    def open_hits(self) -> list[tuple[Item, float]]:
        return [(it, s) for it, s in self.item_hits if not it.terminal]

    @cached_property
    def done_hits(self) -> list[tuple[Item, float]]:
        return [(it, s) for it, s in self.item_hits if it.terminal]

    @cached_property
    def neighbours(self) -> list[tuple[Item, float]]:
        """The best open WORK items: they stand for the request where it has no item."""
        work = [(it, s) for it, s in self.open_hits if it.kind in WORK_KINDS]
        return work[: self.cfg.intake.neighbours]

    def held_by(self, it: Item) -> str:
        """The holder of a LIVE lease on ``it``, else ""."""
        lease = it.lease
        if lease is not None and lease.live(self.now, self.cfg.lease.grace_s):
            return lease.holder
        return ""

    @cached_property
    def _mine(self) -> list[str]:
        return list(dict.fromkeys(textsim.tokens(self.text)))

    def why(self, title: str, body: str = "") -> list[str]:
        """The rarest words ``title``/``body`` share with the request: why it matched."""
        shared = set(textsim.tokens(title, body)) & set(self._mine)
        n, df = self.index.doc_freq(self._mine)
        ranked = sorted(shared, key=lambda t: (-textsim.idf(df.get(t, 0), n), t))
        return ranked[: self.cfg.intake.why_words]

    def capped(self, name: str, found: list, row, line, *, nothing: str = "") -> Section:
        """The section of ``found`` (ranked), cut to the row cap: ``row(x)`` is a row's data
        and ``line(data)`` its printed line."""
        if not found:
            why = nothing or f"nothing scores {self.floor:g} or more (--floor lowers it)"
            return Section(name, EMPTY, why)
        rows = [row(x) for x in found[: self.rows]]
        return Section(
            name, rows=rows, lines=[line(r) for r in rows], left_out=len(found) - len(rows)
        )
