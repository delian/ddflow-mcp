"""Architectural decisions: record them, consult them, supersede them.

The CONSULT half is why this family is worth a typed layer. A decision nobody reads is
a filed document; `applicable()` is the mechanism that turns it into something an agent
about to write a set of paths is HANDED, without having to know it exists or guess a
search term. That only works if both surfaces can ask the same question and get the
same answer, which is what an `Outcome` per operation buys.

Every function here returns one. The human renderings live in
`surfaces/commands/decisions.py` and derive from `data` — they do not recompute.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import ddflow.api._dedupe as DD

from ..config import Config, csv_list
from ..core import globspec as GS
from ..core import ids as IDS
from ..core import outcome as O
from ..core import provenance as PV
from ..core.corrections import corrected as _corrected
from ..core.plain import plain as _plain
from ..core.records import Decision
from ..core.redact import strip_private_fields
from ..infra.store import Store
from ..services import searchcore as SC
from ..services.approvals import view as AV
from ..services.export.query import ExportError, _cutoff
from ..services.guidance.kinds import (
    governing,
    matched_glob,
    overlapping_live,
    unreconciled_with,
)
from ..services.logview import transaction_state, used_now, view_events
from ._base import _load


def _store(repo: Path, log, cfg: Config) -> Store:
    st = Store(repo, cfg)
    st.ensure(log)
    return st


#: How far a decision goes, beside what it says.
_REACH = ("status", "globs", "supersedes")


@dataclass
class Draft:
    """The decision record, named once.

    These twelve fields were spelled out three times — argparse flags, the MCP input
    schema, and the event payload — and a field added to one of them is a field the
    other two silently drop. A dataclass with defaults also answers the lint that
    `decision_add(repo, title, decision, context, consequences, alternatives, globs,
    tags, sources, status, by, item, supersedes, ...)` was a 15-argument function: the
    argument count was a symptom of the missing type, not a reason to shorten the name.

    `globs`, `tags`, `sources` and `supersedes` arrive as comma-separated strings
    because that is what both an argparse flag and a JSON string field give you;
    `csv_list` is the ONE parser for that notation, and `globspec.parse` the one for paths,
    which also takes a JSON array.
    """

    title: str
    decision: str = ""
    id: str = ""
    context: str = ""
    consequences: str = ""
    alternatives: str = ""
    globs: str = ""
    tags: str = ""
    sources: str = ""
    status: str = "accepted"
    by: str = ""
    item: str = ""
    supersedes: str = ""
    #: What the adder says about a possible duplicate (``_dedupe.Answer``).
    answer: DD.Answer | None = None
    #: The id of the ask a person answered, which is what `by="operator"` needs to be
    #: believed (B77e80b2991); without one the decision is stored as an agent's.
    ask: str = ""


def _as_shown(held: Decision, written: dict[str, Any]) -> Decision:
    """``held`` once ``written`` is recorded over it: a text it leaves out stays on show."""
    texts = {k: written[k] or was for k, was in held.words().items()}
    return replace(held, **texts, **{k: written[k] for k in _REACH})


def _spent(events, shown: Decision) -> frozenset[str]:
    """The asks that cannot vouch for ``shown``: each vouches for what it was first given for, one
    decision and no more than that said and reached."""
    first: dict[str, Decision] = {}
    for ev in events:
        if ev.kind == "decision.recorded" and (ask := ev.data.get("attested_by")):
            said = {k: ev.data[k] for k in (*shown.words(), *_REACH) if k in ev.data}
            first.setdefault(str(ask), Decision(ev.subject, **said))
    return frozenset(k for k, d in first.items() if d.id != shown.id or shown.goes_beyond(d))


def _trust_fields(
    st, cfg: Config, events: Callable[[], list], did: str, draft: Draft, written: dict[str, Any]
) -> dict[str, Any]:
    """Who decided, as far as the log can show. `by="operator"` is only the recorder's
    claim: it holds when ``draft.ask`` is an ask a person answered, and is otherwise stored
    as ``decided_by="agent"`` with the claim kept as ``claimed_by`` for `doctor`. An answer
    vouches for ONE decision and only within `[approvals].use_ttl_s` of being given, so an
    old answer to another question is not borrowed for new words.

    ``written`` is the record as the log will hold it. Over the operator's own decision it stays
    theirs, however old the answer, while it says and reaches no more than that did; else it is
    the recorder's, and the answer that vouched for the old words vouches for no others
    (B-decision-rewrite-keeps-operators-word). The record an answer vouches for holds every text
    on show, also one the recorder left out. ``events`` is asked only for an answer: the caller
    holds the log's lock."""
    by, held = (draft.by or "").strip().lower(), st.decisions.get(did)
    theirs = held is not None and held.decided_by.strip().lower() == PV.OPERATOR
    shown = _as_shown(held or Decision(did), written)
    if theirs and not shown.goes_beyond(held):  # whoever records it: the words are theirs
        return {"decided_by": PV.OPERATOR}
    if by != PV.OPERATOR:
        return {"decided_by": draft.by or (PV.AGENT if theirs else "")}
    if draft.ask and AV.answered_by_person(
        st, draft.ask, max_age_s=cfg.approvals.use_ttl_s, spent_on=_spent(events(), shown)
    ):
        return {"decided_by": draft.by, "attested_by": draft.ask, **shown.words()}
    return {"decided_by": PV.AGENT, "claimed_by": draft.by}


def _creates_supersession_cycle(st, item: str, by: str) -> bool:
    """Whether item→by closes a cycle in the replacement graph."""
    if by not in st.decisions:
        return False
    replacement = st.decisions[by].superseded_by
    seen = {by}
    while replacement in st.decisions and replacement not in seen:
        if replacement == item:
            return True
        seen.add(replacement)
        replacement = st.decisions[replacement].superseded_by
    return False


def decision_add(repo: Path, draft: Draft, *, agent: str = "") -> O.Outcome:
    """Record a decision. Refuses without a stated DECISION, not merely a discussion.

    The refusal is the point: a record saying what was *discussed* is indistinguishable
    from notes, and the next agent cannot act on it.
    """
    draft, _spans = strip_private_fields(
        draft,
        (
            "title",
            "decision",
            "context",
            "consequences",
            "alternatives",
            "globs",
            "tags",
            "sources",
            "id",
        ),
    )
    if not draft.decision.strip():
        return O.failed(
            "decision.recorded",
            "--decision is required: the record must say what was DECIDED, not only "
            "what was discussed.",
        )
    globs = GS.parse(draft.globs)
    if why := GS.problem(globs):
        return O.failed("decision.recorded", why)
    log, cfg, st = _load(repo, agent)
    minted = IDS.mint(
        cfg,
        st,
        "decision",
        events=log.read_all,
        given=draft.id,
        hash_parts=(draft.title, draft.decision),
    )
    did = minted.id
    chk = DD.check_add(
        repo,
        log,
        cfg,
        st,
        DD.Record(
            kind="decision",
            event_kind="decision.recorded",
            rid=did,
            title=draft.title,
            body="\n".join(x for x in (draft.context, draft.decision) if x),
            item=draft.item,
            replaces=tuple(csv_list(draft.supersedes)),
        ),
        draft.answer,
    )
    if chk.refusal is not None:
        return chk.refusal
    if chk.extension:
        return DD.extend(log, cfg, chk, "decision.recorded", st=st, globs=globs)
    supersedes = csv_list(draft.supersedes)
    for target in supersedes:
        if target == did:
            return O.failed("decision.recorded", "a decision cannot replace itself", id=did, by=did)
        if target not in st.decisions:
            return O.failed("decision.recorded", f"no such decision {target!r}", id=did, by=did)
        if _creates_supersession_cycle(st, target, did):
            return O.failed(
                "decision.recorded",
                f"superseding {target!r} by {did!r} would create a supersession cycle",
                id=did,
                by=did,
            )
    fields: dict[str, Any] = {
        "title": draft.title,
        "context": draft.context,
        "decision": draft.decision,
        "consequences": draft.consequences,
        "alternatives": draft.alternatives,
        "globs": globs,
        "tags": csv_list(draft.tags),
        "sources": csv_list(draft.sources),
        "status": draft.status,
        "item": draft.item,
        "supersedes": supersedes,
        # What this author could see (B0dcccd8594): see `Decision.saw`.
        "saw": [d.id for d in overlapping_live(st, globs, exclude=did)],
    }
    written = log.redact_data("decision.recorded", fields)
    with transaction_state(log) as now:
        minted = IDS.confirm(
            cfg,
            "decision",
            minted,
            used=used_now(log),
            hash_parts=(draft.title, draft.decision),
        )
        # under the lock: whose word it is depends on what the id says at this moment
        fields |= _trust_fields(now, cfg, lambda: view_events(log), did, draft, written)
        log.append("decision.recorded", did, fields | IDS.key_field(minted) | chk.fields)
        DD.after_add(log, cfg, did, chk)
    return O.ok(
        "decision.recorded",
        id=did,
        status=draft.status,
        supersedes=fields["supersedes"],
        # Carried so BOTH surfaces can warn. A decision with no globs cannot be
        # surfaced automatically to an agent working the code it governs -- it will
        # only ever be found by someone who already went looking. That warning used to
        # print in human mode only.
        ungoverned=not fields["globs"],
        trust=PV.OPERATOR if str(fields["decided_by"]).strip().lower() == PV.OPERATOR else PV.AGENT,
        **({"forged_trust": fields["claimed_by"]} if "claimed_by" in fields else {}),
        **chk.data(),
    )


def decision_supersede(
    repo: Path, item: str, *, by: str = "", reason: str = "", agent: str = ""
) -> O.Outcome:
    """Replace a decision. Never deletes one: how the architecture got here is the part
    a rebuild most needs."""
    log, _cfg, st = _load(repo, agent)
    if item not in st.decisions:
        return O.failed("decision.superseded", f"no such decision {item!r}", id=item)
    if not by:
        return O.failed(
            "decision.superseded",
            "--by <new decision id> is required: a decision is never simply deleted, "
            "it is replaced by one that says what is true now.",
            id=item,
        )
    if by == item:
        return O.failed("decision.superseded", "a decision cannot replace itself", id=item, by=by)
    if by not in st.decisions:
        return O.failed("decision.superseded", f"no such decision {by!r}", id=item, by=by)
    if _creates_supersession_cycle(st, item, by):
        return O.failed(
            "decision.superseded",
            f"superseding {item!r} by {by!r} would create a supersession cycle",
            id=item,
            by=by,
        )
    log.append("decision.superseded", item, {"by": by, "reason": reason})
    # Built directly: `reason` is a WIRE field here (why the decision was replaced) and
    # also the Outcome's own, and the helpers refuse to guess which one you meant.
    return O.Outcome(kind="decision.superseded", data={"id": item, "by": by, "reason": reason})


def decision_show(repo: Path, item: str) -> O.Outcome:
    """One decision in full. The wire body is the decision object itself."""
    _log, _cfg, st = _load(repo)
    d = st.decisions.get(item)
    if not d:
        return O.failed("decision.show", f"no such decision {item!r}", id=item, decision=None)
    fixed = _corrected(st, "decision", item)
    # The wire body is the decision object itself (payload "decision"): the correction trail
    # rides inside it, additive, and `corrections` stays in `data` for the text renderer.
    return O.ok("decision.show", id=item, decision=_plain(d) | fixed, **fixed)


#: The most the listed rows of `decision applicable` take, and the most of a title in one: every
#: lane keeps this answer in its context. `decision show ID` gives a decision in full.
LIST_CHARS = 6000
TITLE_CHARS = 120


def _row(d, *, why: str = "") -> dict[str, Any]:
    title = d.title if len(d.title) <= TITLE_CHARS else d.title[: TITLE_CHARS - 3] + "..."
    return {"id": d.id, "title": title} | ({"why": why} if why else {})


def _within(rows: list[dict[str, Any]], limit: int) -> int:
    """How many of ``rows``, from the first, fit ``limit`` characters."""
    used = 0
    for n, row in enumerate(rows):
        used += len(json.dumps(row))
        if used > limit:
            return n
    return len(rows)


def decision_applicable(repo: Path, item: str) -> O.Outcome:
    """Decisions governing an item's declared files.

    Exit 2 when nothing governs it: "no decision applies" is an answer, and reporting
    it as success is how a caller comes to believe it consulted something.
    """
    _log, _cfg, st = _load(repo)
    it = st.items.get(item)
    if it is None or it.removed:
        gone = " (it was removed from the queue)" if it is not None else ""
        return O.failed(
            "decision.applicable",
            f"no such item {item!r}{gone}",
            id=item,
            applicable=[],
            project_wide=[],
        )
    hits, wide = governing(st, list(it.globs))
    rivals = unreconciled_with(st)
    # Most specific match first: the longest path a matching glob spells out before a `*`.
    matched = sorted(
        ((d, matched_glob(d.globs, it.globs)) for d in hits),
        key=lambda pair: -len(pair[1].split("*", 1)[0]),
    )
    rows = [
        _row(d, why=glob) | ({"unreconciled": rivals[d.id]} if d.id in rivals else {})
        for d, glob in matched
    ]
    shown = _within(rows + [_row(d) for d in wide], LIST_CHARS)
    no_globs = not it.globs
    data: dict[str, Any] = {
        "id": item,
        "globs": list(it.globs),
        "applicable": rows[:shown],
        "project_wide": [_row(d) for d in wide][: max(0, shown - len(rows))],
    }
    if left_out := len(rows) + len(wide) - shown:
        data["left_out"] = left_out
    if no_globs:
        # B5279acad6f: an item that declares no globs matches nothing by path, so the
        # glob-governed decisions (the ones that actually overlap the work) are never
        # matched. One project-wide row then reads as the complete answer; say the path
        # check could not run instead of returning it as success. The project-wide
        # decisions still apply, so this stays O.ok -- only the warning is added.
        data["path_matching"] = "unreachable"
    if not hits and not wide:
        return O.nothing(
            "decision.applicable",
            f"No architectural decisions govern {item}'s files "
            f"({', '.join(it.globs) or 'no globs declared'}).",
            **data,
        )
    return O.ok("decision.applicable", **data)


def decision_search(repo: Path, query: str, *, limit: int = 20) -> O.Outcome:
    """Free-text search across decisions."""
    log, cfg, _st = _load(repo)
    hits = SC.search_table(_store(repo, log, cfg), "decisions", query, limit)
    data: dict[str, Any] = {"query": query, "hits": hits, "count": len(hits)}
    if not hits:
        return O.nothing("decision.search", "no matching decisions", **data)
    return O.ok("decision.search", **data)


def _none_listed(data: dict[str, Any], *, filtered: bool) -> O.Outcome:
    """The answer for an empty listing. `hidden`/`total` say WHICH emptiness this is:
    nothing recorded at all, or nothing left after a filter. Reporting the first for the
    second sends the reader to record a decision they already have."""
    if filtered:
        return O.nothing("decision.list", "No architectural decisions match the filters.", **data)
    return O.nothing(
        "decision.list",
        "No architectural decisions recorded.\n"
        "  ddflow decision add --title '...' --decision '...' --globs 'src/x/*'",
        **data,
    )


def _by_force(st) -> tuple[list, list, list]:
    """(in force, contested, retired). A contested decision is neither in force nor
    retired: it is shown always, flagged, because a rival definition nobody can see is
    the bug (B230e852e10)."""
    every = list(st.decisions.values())
    return (
        [d for d in every if d.live],
        [d for d in every if d.contested],
        [d for d in every if not d.live and not d.contested],
    )


def decision_list(
    repo: Path, *, all: bool = False, since: str = "", limit: int | None = None
) -> O.Outcome:
    """Decisions in force, and any contested ones (flagged); `all` includes the superseded ones.

    `since` keeps those recorded at or after a date/timestamp; `limit` keeps the NEWEST
    N, so the display order (oldest first, the order a decision was made in) never turns
    into a lie about which ones were cut. `total`/`shown` let a surface say what it left
    out, exactly as the viewers do.
    """
    _log, _cfg, st = _load(repo)
    live, contested, dead = _by_force(st)
    rows = live + contested + dead if all else live + contested
    # The projected keys exist on EVERY path, refusals included: the MCP tool declares
    # `payload: "rows"`, so `out.body("rows")` runs before a refusal is rendered and raises
    # KeyError -- the wire shape must hold even when the answer is "no" (roborev on fd7ab63a,
    # which caught the `since` branch too).
    data: dict[str, Any] = {
        # `live` is a property, so plain() leaves it out; the human renderer reads it
        # and crashed with KeyError: 'live' (Bb177c2e0e9).
        "rows": [],
        "live": len(live),
        # How many exist but were not shown -- so the human renderer can say so without
        # folding a second time, and a machine caller can tell "none recorded" from
        # "none in force".
        "hidden": 0 if all else len(dead),
        "all": all,
        "total": len(rows),
        "shown": 0,
        "limit": limit or 0,
    }
    if limit is not None and limit < 0:
        # Refused, like the viewer engine's `limit < 1`: a negative cap silently emptying
        # the list would report "no decisions match" for an argument that cannot mean that.
        return O.refused(
            "decision.list",
            f"limit must be 0 (all) or a positive count, got {limit}",
            **data,
        )
    if since:
        try:
            at_or_after = _cutoff(since)
        except ExportError as exc:
            return O.refused("decision.list", str(exc).replace("--since", "since"), **data)
        rows = [d for d in rows if d.at and at_or_after(d.at)]
    rows.sort(key=lambda x: x.at)
    total = len(rows)  # matched, before the limit cut -- what `shown` is short of
    if limit:
        rows = rows[-limit:] if limit > 0 else []
    data["rows"] = [{**_plain(d), "live": d.live} for d in rows]
    data["total"] = total
    data["shown"] = len(rows)
    if not rows:
        return _none_listed(data, filtered=bool(since or limit))
    return O.ok("decision.list", **data)
