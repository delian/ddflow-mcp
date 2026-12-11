"""The change feed: what changed in the log since a reader last looked (B-rc-changes).

ONE pure function over the log's events from a Lamport mark, for every record kind that
changes what an agent must do or know: rules and the other definitions (``def.*``), decisions,
lessons and research notes. A kind is BINDING when following it is not optional (a rule that
is not merely advisory, a decision, a definition kind whose descriptor says so, anything an
agent weakened and the operator has not acknowledged); the rest is INFORMATIONAL, counted and
listed on request, never pushed.

No daemon, no state: the doors (`services.hookdoors`) call this with the reader's cursor
(`services.seen`) and deliver what it returns. Only events in the log appear, so a record kept
in `.ddflow/local` never reaches another reader. Every summary line passes ``clean`` (the log
redactor) and is somebody's words: a door fences it as data.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from ..core.events import Event
from .spawn import notify as NT

#: event kind -> (record kind, verb); ``None`` record kind = read it from the envelope.
_VERBS: dict[str, tuple[str | None, str]] = {
    "def.recorded": (None, "added"),
    "def.updated": (None, "edited"),
    "def.retired": (None, "retired"),
    "def.superseded": (None, "superseded"),
    "def.merged": (None, "merged"),
    "def.acked": (None, "acked"),
    "decision.recorded": ("decision", "added"),
    "decision.updated": ("decision", "edited"),
    "decision.superseded": ("decision", "superseded"),
    "lesson.recorded": ("lesson", "added"),
    "lesson.updated": ("lesson", "edited"),
    "research.recorded": ("research", "added"),
    "research.updated": ("research", "edited"),
}

#: Record kinds whose changes bind by default; a definition kind says otherwise through
#: ``binding_kinds`` (its descriptor's ``feed``). An ack never binds: it settles one.
BINDING_KINDS = frozenset({"rule", "decision"})
_QUIET_VERBS = frozenset({"acked"})
#: The longest summary or reason a line carries: titles and reasons are somebody's words.
_CAP = 160
#: Control characters (a terminal escape, a newline) never reach a line the feed prints.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class Entry:
    """One change, as a door shows it."""

    kind: str
    id: str
    verb: str
    by: str
    at: str
    lamport: int
    binding: bool
    summary: str
    why: str = ""
    digest: str = ""
    session: str = ""
    weakening: str = ""
    event_id: str = ""

    def line(self) -> str:
        """``kind id verb by agent: summary (why)``: one line, no newline in it."""
        who = f" by {self.by}" if self.by else ""
        why = f" -- {self.why}" if self.why else ""
        weak = f" [agent weakening: {self.weakening}]" if self.weakening else ""
        return f"{self.kind} {self.id} {self.verb}{who}: {self.summary}{why}{weak}"


def _one_line(text: object, clean: Callable[[str], str]) -> str:
    out = " ".join(_CONTROL.sub(" ", clean(str(text or ""))).split())
    return out if len(out) <= _CAP else out[: _CAP - 1] + "…"


def _event_id(ev: Event) -> str:
    """The source log identity (empty for deliberately minimal synthetic events)."""
    synthetic = getattr(ev, "compute_id", None)
    return getattr(ev, "id", "") or (synthetic() if synthetic is not None else "")


def _target(ev: Event) -> tuple[str, str]:
    kind = str(ev.data.get("kind") or ev.subject.partition(":")[0])
    rid = str(ev.data.get("id") or ev.subject.partition(":")[2])
    return kind, rid


def _summary(ev: Event, rid: str) -> str:
    fields = ev.data.get("fields")
    if isinstance(fields, dict) and fields.get("title"):
        return str(fields["title"])
    for name in ("title", "summary", "claim", "question", "decision", "rule"):
        if ev.data.get(name):
            return str(ev.data[name])
    return rid


def _binding(
    kind: str,
    verb: str,
    ev: Event,
    binding_kinds: Mapping[str, bool] | None,
) -> bool:
    if verb in _QUIET_VERBS:
        return False
    if ev.data.get("weakening"):
        return True  # an agent's weakening awaits the operator, whatever the kind
    if binding_kinds is not None and kind in binding_kinds:
        return binding_kinds[kind]
    if kind == "rule":
        fields = ev.data.get("fields")
        level = fields.get("enforcement") if isinstance(fields, dict) else None
        return level != "advisory"  # an update that does not restate it keeps the rule's weight
    return kind in BINDING_KINDS


def _lane_entry(ev: Event, clean: Callable[[str], str]) -> Entry:
    """A spawned lane's one end record (P-spawn.notify): ``lane <id> finished|failed|stalled``,
    binding (its master acts on it); ``services.spawn.notify`` names the verb and the line."""
    d = ev.data if isinstance(ev.data, dict) else {}
    lane = str(d.get("lane") or ev.agent)
    return Entry(
        kind=NT.KIND, id=_one_line(lane, clean), verb=NT.verb_of(str(d.get("class") or "")),
        by=_one_line(ev.agent, clean), at=ev.ts, lamport=ev.lamport, binding=True,
        summary=_one_line(NT.summary_of({**d, "lane": lane}), clean),
        event_id=_event_id(ev),
    )  # fmt: skip


def lane_milestone(report: NT.Milestone, clean: Callable[[str], str]) -> Entry:
    """Render a milestone already scoped to the consuming controller."""
    event = report.event
    return Entry(
        kind=NT.KIND, id=_one_line(report.lane, clean), verb=report.verb,
        by=_one_line(report.by, clean), at=event.ts, lamport=report.lamport, binding=True,
        summary=_one_line(report.summary, clean), event_id=_event_id(event),
    )  # fmt: skip


def entry_of(
    ev: Event,
    *,
    binding_kinds: Mapping[str, bool] | None = None,
    clean: Callable[[str], str] = str,
) -> Entry | None:
    """The change ``ev`` is, or None for an event that is not a record change."""
    if ev.kind == NT.EVENT:
        return _lane_entry(ev, clean)
    spec = _VERBS.get(ev.kind)
    if spec is None:
        return None
    kind, verb = spec
    rid = ev.subject
    if kind is None:
        kind, rid = _target(ev)
    elif ev.data.get("id"):
        rid = str(ev.data["id"])
    return Entry(
        kind=_one_line(kind, clean),
        id=_one_line(rid, clean),
        verb=verb,
        by=_one_line(ev.agent, clean),
        at=ev.ts,
        lamport=ev.lamport,
        binding=_binding(kind, verb, ev, binding_kinds),
        summary=_one_line(_summary(ev, rid), clean),
        why=_one_line(ev.data.get("reason"), clean),
        digest=str(ev.data.get("digest") or ""),
        session=str(ev.data.get("session") or ""),
        weakening=_one_line(ev.data.get("weakening"), clean),
        event_id=_event_id(ev),
    )


def changes(
    events: Iterable[Event],
    since: int = 0,
    *,
    kinds: Iterable[str] | None = None,
    exclude_agent: str | None = None,
    only_agent: str | None = None,
    relevant_to: Callable[[Entry], bool] | None = None,
    binding_kinds: Mapping[str, bool] | None = None,
    clean: Callable[[str], str] = str,
    limit: int = 0,
) -> list[Entry]:
    """The record changes with a Lamport clock above ``since``, oldest first.

    ``exclude_agent`` drops a reader's own changes (it knows them); ``only_agent`` keeps only
    one author's; ``kinds`` narrows to record kinds; ``relevant_to`` keeps what applies to the
    reader's work; ``limit`` keeps the NEWEST that many (0 = all)."""
    want = frozenset(kinds) if kinds else None
    out: list[Entry] = []
    for ev in events:
        if ev.lamport <= since:
            continue
        if exclude_agent is not None and ev.agent == exclude_agent:
            continue
        if only_agent is not None and ev.agent != only_agent:
            continue
        ent = entry_of(ev, binding_kinds=binding_kinds, clean=clean)
        if ent is None or (want is not None and ent.kind not in want):
            continue
        if relevant_to is not None and not relevant_to(ent):
            continue
        out.append(ent)
    out.sort(key=lambda e: (e.lamport, e.id))
    # An operator's ack settles an earlier weakening of the same record: it stops binding.
    acked: dict[tuple[str, str], int] = {}
    for e in out:
        if e.verb == "acked":
            acked[(e.kind, e.id)] = e.lamport
    out = [
        replace(e, binding=False)
        if e.weakening and acked.get((e.kind, e.id), -1) > e.lamport
        else e
        for e in out
    ]
    return out[-limit:] if limit else out


def summarize(entries: list[Entry]) -> dict[str, Any]:
    """Counts by kind and the binding total, for the count line and a cursor."""
    by_kind: dict[str, int] = {}
    for e in entries:
        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
    return {"total": len(entries), "binding": sum(e.binding for e in entries), "kinds": by_kind}


#: item event kind -> (verb, field of its data that says why). The newest one per item stands.
_ITEM_VERBS: dict[str, tuple[str, tuple[str, ...]]] = {
    "item.started": ("started", ()),
    "item.paused": ("paused", ("note",)),
    "item.blocked": ("blocked", ("reason",)),
    "item.abandoned": ("abandoned", ("reason",)),
    "lease.released": ("released", ("note", "reason")),
    "worktree.merged": ("merged", ()),
    "item.completed": ("completed", ()),
}


def _item_summary(ev: Event, clean: Callable[[str], str]) -> str:
    d = ev.data if isinstance(ev.data, dict) else {}
    _verb, fields = _ITEM_VERBS[ev.kind]
    text = next((str(d[f]) for f in fields if d.get(f)), "")
    if ev.kind == "worktree.merged" and d.get("sha"):
        text = f"at {str(d['sha'])[:12]}"
    out = _one_line(text, clean)
    if ev.kind == "item.paused" and any(
        str(o).startswith("approval ") for o in d.get("owed") or []
    ):
        out += " (approval pending)"
    return out


def item_transitions(
    events: Iterable[Event],
    since: int = 0,
    *,
    exclude_agent: str | None = None,
    clean: Callable[[str], str] = str,
    limit: int = 0,
) -> list[Entry]:
    """One entry per item whose state changed above ``since``: the newest transition and its
    reason, with 'and released' when a pause was followed by the release of its lease. Repeated
    transitions of one item collapse (budget); ordered by the log counter, never by wall time.
    ``limit`` keeps the newest that many (0 = all)."""
    last: dict[str, Event] = {}
    paused_at: dict[str, Event] = {}
    for ev in events:
        if ev.lamport <= since or ev.kind not in _ITEM_VERBS:
            continue
        if exclude_agent is not None and ev.agent == exclude_agent:
            continue
        if ev.kind == "item.paused":
            paused_at[ev.subject] = ev
        elif ev.kind != "lease.released":
            paused_at.pop(ev.subject, None)  # any later transition ends the pause story
        if ev.lamport >= (last[ev.subject].lamport if ev.subject in last else -1):
            last[ev.subject] = ev
    out = []
    for item, ev in last.items():
        verb = _ITEM_VERBS[ev.kind][0]
        shown = ev
        if ev.kind == "lease.released" and item in paused_at:
            shown = paused_at[item]
            same = ev.agent == shown.agent
            verb = (
                "paused and released"
                if same
                else f"paused (released by {_one_line(ev.agent, clean)})"
            )
        out.append(
            Entry(
                kind="item",
                id=_one_line(item, clean),
                verb=verb,
                by=_one_line(shown.agent, clean),
                at=ev.ts,
                lamport=ev.lamport,
                binding=False,
                summary=_item_summary(shown, clean),
                event_id=_event_id(ev),
            )
        )
    out.sort(key=lambda e: (e.lamport, e.id))
    return out[-limit:] if limit else out
