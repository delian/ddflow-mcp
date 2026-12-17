"""Fold handlers: links between records, and the wrapper that records an add's links.

`model.HANDLERS` maps each event kind to an `_h_*` function here -- directly, or through
the small wrapper or factory call it shows. Everything in this module is pure."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..events import Event
from ..records import ADD_RELATIONS, RecordLinks, State
from ..records.items import written_at_of


#: kind -> handler. The single declaration of the event vocabulary.
def _links(st: State, record: str) -> RecordLinks:
    return st.links.setdefault(record, RecordLinks(id=record))


def link_targets(v: Any) -> list[str]:
    """A link field is one id or a list of them; anything else names nothing."""
    if isinstance(v, str):
        return [v] if v else []
    if isinstance(v, list | tuple):
        return [x for x in v if isinstance(x, str) and x]
    return []


def _link(st: State, ev: Event, relation: str, target: str, source: str) -> None:
    eid = ev.id or ev.compute_id()
    d = ev.data
    _links(st, ev.subject).link_entries[f"{eid}:{relation}:{target}"] = {
        "event": eid,
        "relation": relation,
        "target": target,
        "by": d.get("by", "") or ev.agent,
        "at": ev.ts,
        "score": d.get("score"),
        "source": source,
        # A `ddflow link --reason` says WHY the pair was settled (`distinct` especially).
        # Carried into the projection, not only the raw event: `addenda`/`show`/`status`
        # spread this dict, and a field written to the event but dropped here is
        # unreadable from every API surface.
        "reason": d.get("reason", ""),
    }


def _linking(handler: Callable[[State, Event], None]) -> Callable[[State, Event], None]:
    """An ADD handler that also records the link fields its event carries."""

    def handle(st: State, ev: Event) -> None:
        handler(st, ev)
        d = ev.data
        for relation in ADD_RELATIONS:
            for target in link_targets(d.get(relation)):
                _link(st, ev, relation, target, "add")
        if isinstance(d.get("dedupe"), dict):
            _links(st, ev.subject).answers[ev.id or ev.compute_id()] = {
                **d["dedupe"],
                "at": ev.ts,
            }

    return handle


def _h_record_extended(st: State, ev: Event) -> None:
    """A verbatim addition to an existing record. Touches nothing the record already says."""
    d = ev.data
    eid = ev.id or ev.compute_id()
    _links(st, ev.subject).additions[eid] = {
        "event": eid,
        "text": d.get("text", ""),
        "who": d.get("who", "") or ev.agent,
        "at": ev.ts,
        "score": d.get("score"),
    }
    added = link_targets(d.get("globs"))
    rec = st.decisions.get(ev.subject) or st.items.get(ev.subject) or st.lessons.get(ev.subject)
    if added and rec is not None:
        rec.globs = list(dict.fromkeys([*rec.globs, *added]))
        # Wider globs rewrite an item's description: the commit that write recorded is the
        # item's from now on. One that recorded none (an older ddflow) was never a review of
        # the description and leaves the item's stamp alone, as `services.freshness` does.
        stamp = written_at_of(d)
        if stamp and rec is st.items.get(ev.subject):
            rec.written_at = stamp
            rec.written_by, rec.written_ts = "edit", ev.ts


def _h_link_recorded(st: State, ev: Event) -> None:
    """A link made after the record was added, or a 'distinct' dismissal."""
    d = ev.data
    # Recorded as given, even a relation this code does not know: a newer ddflow's new
    # relation or a typo must stay visible to a reader, not fold to "nothing happened".
    relation = d.get("relation", "") or "unspecified"
    for target in link_targets(d.get("target")):
        _link(st, ev, relation, target, "later")
