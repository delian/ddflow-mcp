"""The shared list engine behind the task, phase, bug, research and session viewers.

Read-only and pure over a folded `State`: no disk, no new events. A viewer is a
projection of what the fold already knows, so there is nothing here to keep in step
with the writers -- only a decision per kind about which field is "the state", "the
owner" and "the last change", made ONCE below.

Every row is one line of facts (`id kind state title owner updated`); a caller wanting
the whole record uses `show <id>`. The free text that reaches a row (the title, taken
from a title, summary, question or the first words of a session prompt, and the tags)
goes through the same redaction the export documents use. `owner` is an agent id and
`state` a fixed word, neither free text.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..config import Config
from ..core import clock
from ..core import limits as L
from ..core import progress as PR
from ..core.model import Bug, Item, Lesson, ResearchNote, Session, State
from ..core.schedule import inherited_deps, plan
from .export.query import ExportError, _cutoff
from .export.safe import redact_text

KINDS = ("task", "phase", "bug", "research", "lesson", "session")
DEFAULT_LIMIT = 50
MAX_LIMIT = L.LIST_MAX_LIMIT
_TITLE_MAX = 120


class ViewError(ValueError):
    """The request cannot be answered as asked; the message says what to change."""


@dataclass
class View:
    kind: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: Rows that matched the filters, before `limit` cut the list.
    total: int = 0
    limit: int = DEFAULT_LIMIT
    filters: dict[str, str] = field(default_factory=dict)
    #: Where this page starts, and the limit asked for when `MAX_LIMIT` cut it (else None).
    offset: int = 0
    clamped_from: int | None = None

    @property
    def truncated(self) -> bool:
        return self.total > self.offset + len(self.rows)

    @property
    def next(self) -> int | None:
        """The `offset` of the following page, None on the last."""
        return self.offset + len(self.rows) if self.truncated else None


#: Which filters each kind can honour. A filter a kind has no data for is REFUSED, not
#: ignored: `bug list --agent x` returning every bug would read as "x filed all of
#: these", which is a claim the log does not make.
_FILTERS: dict[str, frozenset[str]] = {
    "task": frozenset({"state", "phase", "tag", "agent", "since", "match"}),
    "phase": frozenset({"state", "tag", "agent", "since", "match"}),
    # `item`: the queue item a bug was filed in or affects -- the bug's own `item` field,
    # not its phase (a bug filed against no item has none).
    "bug": frozenset({"state", "phase", "tag", "since", "item", "match"}),
    "research": frozenset({"state", "phase", "tag", "since", "match"}),
    # `owner` is the lesson's `by`: the agent that first recorded it.
    "lesson": frozenset({"state", "tag", "agent", "since", "match"}),
    "session": frozenset({"state", "agent", "since"}),
}


def _one_line(text: str, cfg: Config) -> str:
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    clean = redact_text(first, cfg).text
    return clean if len(clean) <= _TITLE_MAX else clean[: _TITLE_MAX - 1] + "…"


def _phase_of(st: State, it: Item | None) -> str:
    """The phase enclosing `it`, however deeply nested: itself for a phase, the nearest
    phase ancestor for a task or sub-task, "" for none."""
    return PR.phase_of(st, it.id) if it is not None else ""


def _tags(tags: list[str], cfg: Config) -> list[str]:
    return [redact_text(t, cfg).text for t in tags]


def inherited_need_ids(st: State, it: Item) -> list[str]:
    """The dependencies that bind `it`: its own `needs` plus every phase ancestor's,
    deduped in declaration order (`inherited_deps`). A row shows the graph an operator
    actually has to satisfy, not only what `it` declares itself (B8981fa81bd)."""
    out: list[str] = []
    seen: set[str] = set()
    for _owner, dep in inherited_deps(st, it):
        if dep not in seen:
            seen.add(dep)
            out.append(dep)
    return out


def _item_row(st: State, it: Item, cfg: Config) -> dict[str, Any]:
    updated = it.completed_at or it.created_at
    if it.lease is not None:
        renewed = clock.iso_at(it.lease.renewed_at)
        updated = max(updated, renewed)
    return {
        "id": it.id,
        "kind": it.kind,
        "state": it.state,
        "title": _one_line(it.title, cfg),
        "owner": it.lease.holder if it.lease else "",
        "updated": updated,
        "phase": _phase_of(st, it),
        "tags": _tags(it.tags, cfg),
        # The folded value, including Item's standard default for a legacy event that omitted it.
        "priority": it.priority,
        # What a plan audit needs without the index: the edges and the declared files.
        "parent": it.parent or "",
        "needs": inherited_need_ids(st, it),
        "globs": list(it.globs),
    }


def _bug_row(b: Bug, cfg: Config, st: State) -> dict[str, Any]:
    it = st.items.get(b.item)
    return {
        "id": b.id,
        "kind": "bug",
        "state": b.resolution or "open",
        "title": _one_line(b.title or b.summary, cfg),
        "owner": "",
        "updated": b.fixed_at or b.invalid_at or b.found_at,
        "phase": _phase_of(st, it),
        "tags": _tags(b.tags, cfg),
        # The queue item the bug is against (`""` when it names none): `--item` filters on
        # this, and it is the bug's OWN field -- `phase` is derived from the same item, but
        # a bug can name an item whose phase differs from where it was filed.
        "item": b.item,
        # The two columns a reader scanning a bug list needs: what guards the fix
        # (B227585c781 records the tests one by one) and the lesson the close recorded.
        # `show <id>` has the whole record; these are the facts that belong in a row.
        "regression_tests": list(b.regression_tests),
        "lesson": b.lesson,
    }


def _lesson_row(ls: Lesson, cfg: Config) -> dict[str, Any]:
    return {
        "id": ls.id,
        "kind": "lesson",
        # Two states in one word each: a lesson is still believed, or replaced.
        "state": "superseded" if ls.superseded_by else "contested" if ls.contested else "live",
        "title": _one_line(ls.title or ls.rule, cfg),
        "owner": ls.by,
        "updated": ls.at,
        "phase": "",
        "tags": _tags(ls.tags, cfg),
    }


def _research_row(r: ResearchNote, cfg: Config, st: State) -> dict[str, Any]:
    it = st.items.get(r.item)
    return {
        "id": r.id,
        "kind": "research",
        "state": (r.verdict or "unverdicted").lower(),
        "title": _one_line(r.question or r.claim, cfg),
        "owner": "",
        "updated": r.at,
        "phase": _phase_of(st, it),
        "tags": _tags(r.tags, cfg),
    }


def _session_row(s: Session, cfg: Config) -> dict[str, Any]:
    first = s.prompts[0].get("text", "") if s.prompts else ""
    return {
        "id": s.id,
        "kind": "session",
        "state": "ended" if s.ended_at else "open",
        "title": _one_line(first or s.model, cfg),
        "owner": s.agent,
        "updated": s.ended_at or s.started_at,
        "phase": "",
        "tags": [],
    }


def _candidates(st: State, kind: str, cfg: Config) -> list[dict[str, Any]]:
    if kind == "task":
        return [_item_row(st, i, cfg) for i in st.items.values() if i.is_work and not i.removed]
    if kind == "phase":
        return [_item_row(st, i, cfg) for i in st.phases()]
    if kind == "bug":
        return [_bug_row(b, cfg, st) for b in st.bugs.values()]
    if kind == "research":
        return [_research_row(r, cfg, st) for r in st.research.values()]
    if kind == "lesson":
        return [_lesson_row(ls, cfg) for ls in st.lessons.values()]
    return [_session_row(s, cfg) for s in st.sessions.values()]


def _since_pred(since: str) -> Callable[[dict[str, Any]], bool]:
    try:
        at_or_after = _cutoff(since)
    except ExportError as exc:
        raise ViewError(str(exc).replace("--since", "since")) from None
    return lambda r: bool(r["updated"]) and bool(at_or_after(r["updated"]))


def _match_pred(match: str) -> Callable[[dict[str, Any]], bool]:
    # Server-side text filter (id or title, case-insensitive substring): the reason no
    # caller needs `| grep`, which a paged list defeats (Bd515797884).
    needle = match.lower()
    return lambda r: needle in r["id"].lower() or needle in r["title"].lower()


def _filter_rows(rows: list[dict[str, Any]], cfg: Config, **given: str) -> list[dict[str, Any]]:
    """`rows` narrowed by every filter that is set (each one a plain AND): `state`, `phase`,
    `tag`, `agent`, `item`, `match`, `since`."""
    want_tag = redact_text(given["tag"], cfg).text  # compared as the row shows it
    preds: dict[str, Callable[[dict[str, Any]], bool]] = {
        "state": lambda r: r["state"].lower() == given["state"].lower(),
        "phase": lambda r: r["phase"] == given["phase"],
        "tag": lambda r: want_tag in r["tags"],
        "agent": lambda r: r["owner"] == given["agent"],
        # Only kinds that carry an `item` may be filtered by one (`_FILTERS`); `.get` keeps
        # this honest if a future kind with the filter lacks the field.
        "item": lambda r: r.get("item") == given["item"],
    }
    for name, pred in preds.items():
        if given[name]:
            rows = [r for r in rows if pred(r)]
    if given["match"]:
        rows = list(filter(_match_pred(given["match"]), rows))
    if given["since"]:
        rows = list(filter(_since_pred(given["since"]), rows))
    return rows


def list_view(  # noqa: PLR0913 -- one reader carries every viewer filter
    st: State,
    cfg: Config,
    kind: str,
    *,
    state: str = "",
    phase: str = "",
    tag: str = "",
    agent: str = "",
    since: str = "",
    item: str = "",
    match: str = "",
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> View:
    """Rows of `kind`, newest change first (ties by id), at most `limit` of them."""
    if kind not in KINDS:
        raise ViewError(f"unknown kind {kind!r}: one of {', '.join(KINDS)}")
    asked = {
        "state": state,
        "phase": phase,
        "tag": tag,
        "agent": agent,
        "since": since,
        "item": item,
        "match": match,
    }
    given = {k: v for k, v in asked.items() if v}
    unsupported = sorted(k for k in given if k not in _FILTERS[kind])
    if unsupported:
        raise ViewError(
            f"{kind} has no {', '.join(unsupported)} to filter by "
            f"(it supports: {', '.join(sorted(_FILTERS[kind]))})"
        )
    if limit < 0:
        raise ViewError(f"limit must be at least 0 (0 = the most, {MAX_LIMIT}), got {limit}")
    if offset < 0:
        raise ViewError(f"offset must be at least 0, got {offset}")
    # 0 is "the most a list gives", as over MCP; a larger one is cut to it and says so.
    clamped_from = limit if limit > MAX_LIMIT else None
    limit = min(limit, MAX_LIMIT) or MAX_LIMIT
    if phase and not (phase in st.items and st.items[phase].kind == "phase"):
        raise ViewError(f"no phase {phase!r}")

    rows = _filter_rows(
        _candidates(st, kind, cfg),
        cfg,
        state=state,
        phase=phase,
        tag=tag,
        agent=agent,
        item=item,
        match=match,
        since=since,
    )
    # Two stable sorts: id ascending, then newest first, so equal timestamps keep id order.
    rows.sort(key=lambda r: r["id"])
    rows.sort(key=lambda r: r["updated"], reverse=True)
    if offset and offset >= len(rows):
        raise ViewError(f"offset {offset} is past the end: {len(rows)} {kind} rows match")
    return View(
        kind=kind,
        rows=rows[offset : offset + limit],
        total=len(rows),
        limit=limit,
        filters=given,
        offset=offset,
        clamped_from=clamped_from,
    )


def phase_view_tally(
    st: State, cfg: Config, *, agent: str = "", now: float | None = None
) -> tuple[dict[str, int], dict[str, int]]:
    """Per-phase ready and blocked task counts from one whole-queue planner read.

    Ready includes ``capped``: a dependency-clean task remains ready when an offer cap
    trims it. The cap is an offer policy, not a phase property, so its configurable limit
    must not make ready work disappear from a stable progress view (Bdcce70d036). A cap-held
    item also appears in ``Plan.blocked`` and is excluded from the blocked count here.

    ``overlapped`` is different: it conflicts with an item in the planner's independent
    offer, so it stays in this view's blocked count rather than being presented as ready
    work (unlike a merely cap-held item). This is the accepted ready/blocked view, not a
    verbatim copy of ``Plan.summary``'s diagnostic buckets.
    """
    p = plan(st, cfg, kind="task", now=now, agent=agent)
    ready: dict[str, int] = {}
    blocked: dict[str, int] = {}
    for it in p.ready:
        if ph := _phase_of(st, it):
            ready[ph] = ready.get(ph, 0) + 1
    capped = set(p.capped)
    for cid in capped:
        it = st.items.get(cid)
        ph = _phase_of(st, it) if it is not None else ""
        if ph:
            ready[ph] = ready.get(ph, 0) + 1
    for b in p.blocked:
        if b.item in capped:
            continue
        it = st.items.get(b.item)
        ph = _phase_of(st, it) if it is not None else ""
        if ph:
            blocked[ph] = blocked.get(ph, 0) + 1
    return ready, blocked
