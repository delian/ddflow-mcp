"""The fold of the `def.*` events into `State.defs` (`core.defs` holds the record)."""

from __future__ import annotations

from typing import Any

from ..defs import ACTIVE, MERGED, RETIRED, SUPERSEDED, DefRecord, digest, key
from ..events import Event
from ..records import State


def _target(ev: Event) -> tuple[str, str]:
    """(kind, id) an event is about, from its envelope; the subject when the envelope is
    short (a hand-written event)."""
    kind = str(ev.data.get("kind") or ev.subject.partition(":")[0])
    rid = str(ev.data.get("id") or ev.subject.partition(":")[2])
    return kind, rid


def _note(rec: DefRecord, ev: Event, **extra: Any) -> None:
    """One history entry. An event's provenance beyond its author is kept here too, so a
    status event's (which does not replace the record's) is never lost."""
    prov = ev.data.get("provenance")
    if isinstance(prov, dict) and set(prov) - {"by"}:
        extra["provenance"] = dict(prov)
    entry = {
        "event": ev.kind,
        "at": ev.ts,
        "by": ev.agent,
        "digest": rec.digest,
        "lamport": ev.lamport,
    }
    entry.update({k: v for k, v in extra.items() if v})
    rec.history.append(entry)
    rec.updated_at = ev.ts


def _why(ev: Event) -> str:
    """The reason a content event (recorded, updated) carries beside its fields: a merge, a
    restore, a split part says why. Absent on the events older ddflows wrote."""
    return str(ev.data.get("reason") or "")


def _record(st: State, ev: Event) -> DefRecord:
    """The record an event is about, created when an update or a status change arrives
    before its definition (a shard merged out of order): the definition then replaces the
    fields and keeps the history."""
    kind, rid = _target(ev)
    k = key(kind, rid)
    rec = st.defs.get(k)
    if rec is None:
        rec = st.defs[k] = DefRecord(kind=kind, id=rid, at=ev.ts, by=ev.agent)
        # A merge into this one folded before it existed (shards out of order) still
        # counts: the absorbed records are found by their successor, in either order.
        rec.merged_from = [
            o.id
            for o in st.defs.values()
            if o.kind == kind and o.status == MERGED and o.successor == rid and o.id != rid
        ]
    return rec


def _envelope(rec: DefRecord, ev: Event, *, content: bool = True) -> None:
    """Source and provenance from the event. Only a CONTENT event (recorded, updated)
    sets the provenance: a status change's author is in the history, and taking its
    provenance would drop what the content's said (where an import read it, say)."""
    if "source" in ev.data:
        rec.source = str(ev.data.get("source") or "")
    prov = ev.data.get("provenance")
    if content and isinstance(prov, dict):
        rec.provenance = dict(prov)


def _weaken(rec: DefRecord, ev: Event) -> str:
    """The weakening ``ev`` carries (the write path stamps one only for an AGENT's weakening),
    recorded on the record as awaiting acknowledgement and shown in the history entry."""
    why = str(ev.data.get("weakening") or "")
    if why:
        rec.weakening = why
    return why


def h_recorded(st: State, ev: Event) -> None:
    """A whole definition: its fields REPLACE the previous ones, and recording a retired,
    superseded or merged definition again brings it back. When it was first recorded,
    by whom, what was merged into it and its history are kept."""
    rec = _record(st, ev)
    fields = ev.data.get("fields")
    rec.fields = dict(fields) if isinstance(fields, dict) else {}
    rec.digest = str(ev.data.get("digest") or digest(rec.fields))
    if rec.status == MERGED:  # brought back: no longer part of what absorbed it
        into = st.defs.get(key(rec.kind, rec.successor))
        if into is not None and rec.id in into.merged_from:
            into.merged_from.remove(rec.id)
    rec.status, rec.successor, rec.reason = ACTIVE, "", ""
    _envelope(rec, ev)
    weak = _weaken(rec, ev)
    _note(rec, ev, reason=_why(ev), weakening=weak)


def h_updated(st: State, ev: Event) -> None:
    """Only the fields the event carries change; a field set to None is removed."""
    rec = _record(st, ev)
    fields = ev.data.get("fields")
    for name, value in (fields if isinstance(fields, dict) else {}).items():
        if value is None:
            rec.fields.pop(name, None)
        else:
            rec.fields[name] = value
    rec.digest = str(ev.data.get("digest") or digest(rec.fields))
    _envelope(rec, ev)
    weak = _weaken(rec, ev)
    _note(rec, ev, reason=_why(ev), weakening=weak)


def h_retired(st: State, ev: Event) -> None:
    rec = _record(st, ev)
    rec.status, rec.successor = RETIRED, ""
    rec.reason = str(ev.data.get("reason") or "")
    _envelope(rec, ev, content=False)
    into = ev.data.get("split_into")
    weak = _weaken(rec, ev)
    _note(
        rec,
        ev,
        reason=rec.reason,
        split_into=list(into) if isinstance(into, list) else [],
        weakening=weak,
    )


def h_superseded(st: State, ev: Event) -> None:
    """Replaced by ``successor``, another definition of the same kind."""
    rec = _record(st, ev)
    rec.status = SUPERSEDED
    rec.successor = str(ev.data.get("successor") or "")
    rec.reason = str(ev.data.get("reason") or "")
    _envelope(rec, ev, content=False)
    weak = _weaken(rec, ev)
    _note(rec, ev, reason=rec.reason, successor=rec.successor, weakening=weak)


def h_merged(st: State, ev: Event) -> None:
    """Folded into ``successor`` (same kind), which records that it absorbed this one."""
    rec = _record(st, ev)
    rec.status = MERGED
    rec.successor = str(ev.data.get("successor") or "")
    rec.reason = str(ev.data.get("reason") or "")
    _envelope(rec, ev, content=False)
    weak = _weaken(rec, ev)
    _note(rec, ev, reason=rec.reason, successor=rec.successor, weakening=weak)
    into = st.defs.get(key(rec.kind, rec.successor))
    if into is not None and rec.id not in into.merged_from:
        into.merged_from.append(rec.id)


def h_acked(st: State, ev: Event) -> None:
    """The operator acknowledged an agent's weakening of the record (`def.acked`): the record
    is no longer awaiting acknowledgement. The ack is an operator act and changes no fields."""
    rec = _record(st, ev)
    # the ack names a DIGEST, the record version it acknowledges; a missing digest or a stale
    # ack of an older version does not clear a weakening introduced since.
    if str(ev.data.get("digest") or "") == rec.digest and rec.digest:
        rec.weakening = ""
    _envelope(rec, ev, content=False)
    _note(rec, ev)


#: event kind -> its handler, for `model.HANDLERS`.
DEF_HANDLERS = {
    "def.recorded": h_recorded,
    "def.updated": h_updated,
    "def.retired": h_retired,
    "def.superseded": h_superseded,
    "def.merged": h_merged,
    "def.acked": h_acked,
}
