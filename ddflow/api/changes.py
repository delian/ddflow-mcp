"""`ddflow changes`: what changed in the log since this reader last looked (B-rc-changes).

The feed is `services/changefeed.py`, the per-reader cursor `services/seen.py` and the doors
(brief, claim, hooks, MCP replies) `services/hookdoors.py`; this is the explicit door:
``--since last`` (default; delivers, so the cursor moves), ``--since <lamport|date>`` and
``--all`` (read only), ``--ack`` (advance without reading) and ``--weakening`` (the operator's
list of agent changes awaiting acknowledgement).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..core import provenance as PV
from ..core.model import fold
from ..services import changefeed as CF
from ..services import hookdoors as HD
from ..services import seen as SN
from ..services.spawn.notify import MasterUnavailable
from ._base import _load

KIND = "changes.report"


def _since(raw: str) -> tuple[int | None, str]:
    """``(lamport, date)``: ``last`` is (None, ''); digits a Lamport mark; else a date prefix."""
    raw = (raw or "last").strip()
    if raw == "last":
        return None, ""
    if re.fullmatch(r"\d+", raw):
        return int(raw), ""
    return 0, raw


def _weakening(st, clean) -> list[CF.Entry]:
    """Each record with an unacknowledged agent weakening, as the entry that made it."""
    out: list[CF.Entry] = []
    for rec in st.defs.values():
        if not getattr(rec, "weakening", ""):
            continue
        last = next((h for h in reversed(rec.history) if h.get("weakening")), {})
        out.append(
            CF.Entry(
                kind=rec.kind,
                id=rec.id,
                verb=str(last.get("event", "def.updated")).removeprefix("def."),
                by=str(last.get("by", "")),
                at=str(last.get("at", "")),
                lamport=int(last.get("lamport") or 0),
                binding=True,
                summary=clean(str(rec.fields.get("title") or rec.id))[:160],
                why=clean(str(last.get("reason") or ""))[:160],
                digest=rec.digest,
                weakening=clean(rec.weakening)[:160],
            )
        )
    return sorted(out, key=lambda e: e.lamport)


def _row(e: CF.Entry) -> dict[str, Any]:
    return {
        "kind": e.kind,
        "id": e.id,
        "verb": e.verb,
        "by": e.by,
        "at": e.at,
        "lamport": e.lamport,
        "binding": e.binding,
        "summary": e.summary,
        "why": e.why,
        "digest": e.digest,
        "weakening": e.weakening,
        "fenced": HD._fence(e),
    }


def _delivers(args: dict, mark: int | None, kinds: list[str]) -> bool:
    """Whether this read is the reader's own cursor read (so it moves the cursor): not a
    mark or date read, ``--all``, or a filtered or limited one, which shows only part of what
    is pending."""
    return (
        mark is None
        and not args.get("all")
        and not kinds
        and not args.get("mine")
        and not int(args.get("limit") or 0)
    )


def _includes_lane_reports(args: dict, kinds: list[str]) -> bool:
    return not args.get("mine") and (not kinds or "lane" in kinds)


def _read(repo: Path, log, cfg, args: dict, events) -> tuple[list[CF.Entry], bool]:
    """``(changes, delivering)`` for the arguments: ``delivering`` is true when the reader's
    cursor is the base (so the caller moves it)."""
    reader = log.agent_id
    mark, date = _since(str(args.get("since") or ("0" if args.get("all") else "last")))
    kinds = [k for k in str(args.get("kind") or "").split(",") if k]
    delivering = _delivers(args, mark, kinds)
    cur = SN.read(repo, reader)
    # A reader that never looked starts now (as the brief does): `--all` reads the history.
    base = (HD._mark_of(events) if cur.fresh else int(cur.mark or 0)) if mark is None else mark
    hide_own = bool(args.get("others")) or (delivering and not args.get("mine"))
    found = CF.changes(
        events,
        base,
        kinds=kinds or None,
        exclude_agent=reader if hide_own else None,
        only_agent=reader if args.get("mine") else None,
        relevant_to=HD._masters_lanes(repo, reader, None),
        binding_kinds=HD._binding_kinds(),
        clean=HD._clean(cfg),
    )
    if _includes_lane_reports(args, kinds):
        found.extend(HD.lane_milestones(repo, events, cfg, reader, base))
        found.sort(key=lambda e: (e.lamport, e.id))
    found = [e for e in found if e.at >= date] if date else found
    return (HD._unshown(found, cur) if delivering else found), delivering


def report(repo: Path, args: dict, agent: str = "") -> O.Outcome:
    """The changes for this reader, per the arguments (see the module docstring)."""
    log, cfg, _loaded = _load(repo, agent)
    scope = str(args.get("which") or "")
    args = {
        **args,
        **{n: args.get(n) or scope == n for n in ("mine", "others", "ack", "weakening")},
    }
    if args.get("mine") and args.get("others"):
        return O.failed(KIND, "give --mine or --others, not both (they select opposite sets)")
    reader = log.agent_id
    events = log.read_all()
    limit = int(args.get("limit") or 0)
    if args.get("ack"):
        SN.advance(repo, reader, HD._mark_of(events), HD._sizes(log))
        return O.ok(KIND, entries=[], total=0, binding=0, acked=True, reader=reader, limit=0)
    if args.get("weakening"):
        return _out(_weakening(fold(events, strict=False), HD._clean(cfg)), reader, limit=limit)
    try:
        found, delivering = _read(repo, log, cfg, args, events)
    except MasterUnavailable as exc:
        return O.nothing(
            KIND, str(exc), entries=[], total=0, binding=0, acked=False, reader=reader, limit=limit
        )
    if delivering:
        SN.advance(
            repo,
            reader,
            HD._mark_of(events),
            HD._sizes(log),
            delivered=CF.summarize(found)["kinds"],
            pushed=bool(found),
            extra={"lane_after": None, "shown_after": None},
        )
    return _out(found, reader, limit=limit)


def _out(found: list[CF.Entry], reader: str, *, limit: int) -> O.Outcome:
    total = len(found)
    shown = found[-limit:] if limit else found
    return O.ok(
        KIND,
        entries=[_row(e) for e in shown],
        total=total,
        binding=sum(e.binding for e in found),
        reader=reader,
        limit=limit,
        acked=False,
    )


def text(out, a) -> str:
    d = out.data
    if d.get("acked"):
        return "cursor advanced: the changes up to now are marked as seen."
    if not d["entries"]:
        return "no changes."
    lines = [f"{d['total']} change(s), {d['binding']} binding. {PV.DATA_RULE}"]
    for e in d["entries"]:
        lines.append(f"- {'[binding] ' if e['binding'] else ''}{e['fenced']}")
    if d["total"] > len(d["entries"]):
        lines.append(f"... {d['total'] - len(d['entries'])} older (--limit 0 lists all)")
    return "\n".join(lines)
