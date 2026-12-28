"""The doors the change feed reaches a session through: one builder (B-rc-changes).

The feed itself is `services.changefeed`, the cursor `services.seen`. This module decides WHAT
a door shows and WHEN, so the handlers that call it stay one-liners:

* `brief_section`: ``Changed since you last looked (N)`` in the brief and at SessionStart.
  A FRESH reader sees nothing (the brief is the state) and its cursor starts now; a resumed
  one sees what changed since it last looked; its own changes are left out.
* `claim_section`: the BINDING changes under an item since it was last started, for records
  that apply to the item's globs.
* `push`: a prompt, pre-tool or post-tool hook, or an MCP reply: only a BINDING, relevant,
  undelivered change, at most once per ``[changes].min_interval_s``.
* `count_line`: the operator's ``N agent changes await your acknowledgement``.

Everything shown is somebody's words: each line is redacted by the feed and fenced as data.
The cursor advances only after a door DELIVERED (`seen.advance`), never for what was computed.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import provenance as PV
from ..core import redact as R
from ..core.admission import conflicts
from ..core.budget import approx_tokens
from ..core.defs import key as def_key
from ..core.digest import hasher
from ..core.events import Event
from ..core.model import fold
from ..core.secret_shapes import session_secret_patterns
from ..infra.log._catchup import since
from . import changefeed as CF
from . import seen as SN
from .spawn import notify as NT

#: A file written to less than this many seconds ago is judged by its bytes, not by its times: a
#: file system may count in whole seconds, or two.
SETTLED_S = 3.0
_BLOCK = 1 << 20


def _sizes(log) -> tuple[tuple[str, int], ...]:
    """Per shard (name, size): the cheap fingerprint of how much log there is."""
    return tuple((n, s) for n, s, _h in log.mark(clock=False).shards)


def _clean(cfg: Config) -> Callable[[str], str]:
    patterns = tuple(session_secret_patterns(cfg.session, cfg.log.redact_builtin_shapes))
    return lambda text: R.mask_secrets(text, patterns)[0]


def _binding_kinds() -> dict[str, bool]:
    """Each declared record kind's feed weight (its descriptor's ``feed``); none when the
    record registry is not loaded (the defaults of the feed then apply)."""
    try:  # by name: services must not import the API layer statically
        reg = importlib.import_module("ddflow.api.records")
    except ImportError:  # the feed must not depend on the API surface being importable
        return {}
    out: dict[str, bool] = {}
    for kind in getattr(reg, "KINDS", {}).values():
        feed = getattr(kind, "feed", None)
        if feed is not None:
            out[kind.def_kind] = bool(feed.binding)
    return out


def _mark_of(events: Iterable[Event]) -> int:
    return max((e.lamport for e in events), default=0)


def _fence(e: CF.Entry) -> str:
    return PV.fence(
        e.kind,
        e.id,
        f"{e.verb} by {e.by or 'unknown'}: {e.summary}"
        + (f" -- {e.why}" if e.why else "")
        + (f" [agent weakening: {e.weakening}]" if e.weakening else ""),
        PV.Origin(PV.AGENT, e.by),
    )


def _lane_key(e: CF.Entry) -> tuple[int, str]:
    """The stable order lane ends are shown in: Lamport clock, then lane id."""
    return (e.lamport, e.id)


def _entry_key(e: CF.Entry) -> tuple[int, str, str, str, str, str]:
    """The source event identity plus its ordering fields; record fields alone can collide."""
    return (e.lamport, e.kind, e.id, e.verb, e.by, e.event_id)


def _shown_keys(cur: SN.Seen) -> list[tuple[int, str, str, str, str, str]]:
    """Entries already shown while the cursor waits behind an omitted one.

    Missing or malformed schema-1 ``extra`` data simply replays: it never loses a change.
    A legacy five-field row keeps an empty event identity for synthetic/older entries.
    """
    raw = cur.extra.get("shown_after")
    if not isinstance(raw, list):
        return []
    out = []
    for row in raw:
        if not isinstance(row, list):
            continue
        try:
            lamport, kind, rid, verb, by, *tail = row
            if len(tail) > 1:
                continue
            event_id = str(tail[0]) if tail else ""
            out.append((int(lamport), str(kind), str(rid), str(verb), str(by), event_id))
        except (TypeError, ValueError):
            continue
    return out


def _door_line(e: CF.Entry) -> str:
    return f"- {'[binding] ' if e.binding else ''}{_fence(e)}"


def _displayed(
    entries: list[CF.Entry], text: str, *, prefix: bool = False
) -> tuple[list[CF.Entry], list[CF.Entry]]:
    """Partition entry OCCURRENCES by the exact lines emitted, consuming duplicate fences.

    With ``prefix``, a lane end after the first omitted occurrence returns to the pending
    partition even if it was emitted, preserving the existing ordered lane delivery contract.
    """
    available = text.splitlines()
    shown, cut = [], []
    for e in entries:
        line = _door_line(e)
        if line not in available:
            cut.append(e)
            continue
        available.remove(line)
        shown.append(e)
    if prefix and cut:
        first = next(i for i, e in enumerate(entries) if e is cut[0])
        return entries[:first], entries[first:]
    return shown, cut


def _replay_extra(
    cur: SN.Seen, next_mark: int, shown: list[CF.Entry]
) -> dict[str, list[list[object]]]:
    """JSON replay IDs above ``next_mark``; older IDs can never be read again."""
    keys = sorted(
        [*_shown_keys(cur), *(_entry_key(e) for e in shown)],
        key=lambda key: (key[0], key[1:]),
    )
    return {"shown_after": [list(key) for key in keys if key[0] > next_mark]}


def _unshown(found: list[CF.Entry], cur: SN.Seen) -> list[CF.Entry]:
    """Remove only entries this reader already saw while omitted entries remain pending.

    Legacy ``lane_after`` is deliberately not a filter: its threshold cannot distinguish an
    already-shown lane from a newly readable lower-position lane. A soft upgrade may replay
    the old position once, then exact identities preserve at-least-once without new repeats.
    """
    shown = _shown_keys(cur)
    out = []
    for e in found:
        key = _entry_key(e)
        if key not in shown:
            out.append(e)
            continue
        shown.remove(key)  # one replay ID suppresses one occurrence, never its equal-key twin
    return out


def _ack(
    repo: Path,
    reader: str,
    cur: SN.Seen,
    found: list[CF.Entry],
    text: str,
    mark: int,
    sizes: tuple[tuple[str, int], ...],
    kept: dict[str, Any] | None = None,
) -> None:
    """Acknowledge delivered entries, leaving every entry cut for length pending.

    While a backlog drains, the mark sits immediately before its earliest omitted entry and
    empty shard sizes force a reread. Legacy ``lane_after`` thresholds are retired and cleared;
    ``shown_after`` suppresses exactly the entries already shown above that mark, so a newly
    readable lane below another lane's position is never swallowed. Both clear after the drain.
    A count-only output remains the configured full delivery and advances normally.
    """
    lanes = sorted((e for e in found if e.kind == NT.KIND), key=_lane_key)
    # Only the in-order lane PREFIX counts as shown: a skipped long line stays ahead of shorter
    # later lines, preserving their exact-once order when one door cuts for length.
    shown_lanes, cut_lanes = _displayed(lanes, text, prefix=True)
    others = sorted(
        (e for e in found if e.kind != NT.KIND),
        key=lambda e: (not e.binding, -e.lamport, ""),
    )
    shown_others, cut_others = _displayed(others, text)
    cut = [*cut_lanes, *cut_others]
    kinds = CF.summarize(found)["kinds"]
    if cut and (shown_lanes or shown_others):
        next_mark = min(e.lamport for e in cut) - 1
        # Entries at or below the new mark can never be read again; retaining their keys would
        # only grow the cursor. The rest are replay identities, not record text or secrets.
        extra: dict[str, Any] = _replay_extra(cur, next_mark, [*shown_lanes, *shown_others])
        extra["lane_after"] = None
        SN.advance(repo, reader, next_mark, (), delivered=kinds, pushed=True, extra=extra)
        return
    clear = {key: None for key in ("lane_after", "shown_after") if cur.extra.get(key) is not None}
    extra = {**clear, **(kept or {})}
    SN.advance(repo, reader, mark, sizes, delivered=kinds, pushed=True, extra=extra or None)


def _lines(entries: list[CF.Entry], max_lines: int) -> list[str]:
    """A reader's own lane ends first, oldest first (P-spawn.notify: only its master is ever shown
    one), then binding (newest first inside each class), at most ``max_lines``, the rest counted."""
    ranked = sorted(  # lane ends oldest first: one cut now is the first shown by the next door
        entries,
        key=lambda e: (
            (0, False, *_lane_key(e)) if e.kind == NT.KIND else (1, not e.binding, -e.lamport, "")
        ),
    )
    shown = [_door_line(e) for e in ranked[:max_lines]]
    more = len(ranked) - len(shown)
    if more > 0:
        shown.append(f"+{more} more: `ddflow changes`")
    return shown


def _cut(lines: list[str], head: str, max_tokens: int) -> str:
    """``head`` and as many ``lines`` as fit ``max_tokens`` from the top. The count line (a
    trailing ``+M more``) and the head are always kept, and the count says how many changes
    are not shown: those ``_lines`` left out plus the lines cut here."""
    if max_tokens <= 0:
        return head
    more = 0
    if lines and lines[-1].startswith("+") and " more:" in lines[-1]:
        more = int(lines[-1][1:].split(" ", 1)[0])
        lines = lines[:-1]
    kept: list[str] = []
    used = approx_tokens(head)
    lane_cut = False
    for ln in lines:
        lane = f'kind="{NT.KIND}"' in ln
        if (lane and lane_cut) or (kept and used + approx_tokens(ln) > max_tokens):
            lane_cut |= lane
            more += 1
            continue
        kept.append(ln)
        used += approx_tokens(ln)
    if more:
        kept.append(f"+{more} more: `ddflow changes`")
    return "\n".join([head, *kept])


def pending(
    repo: Path,
    log,
    cfg: Config,
    reader: str,
    *,
    relevant_to: Callable[[CF.Entry], bool] | None = None,
    since: int | None = None,
) -> tuple[list[CF.Entry], int, tuple[tuple[str, int], ...], SN.Seen]:
    """``(changes, mark, sizes, cursor)``: the other readers' changes above the cursor. An
    up-to-date reader (same shard sizes as at its last delivery) reads NO event."""
    cur = SN.read(repo, reader)
    sizes = _sizes(log)
    if since is None and not cur.fresh and cur.sizes == sizes:
        return [], int(cur.mark or 0), sizes, cur
    events = log.read_all()
    mark = _mark_of(events)
    if since is None and cur.fresh:
        return [], mark, sizes, cur  # a fresh reader: the brief is the state
    base = since if since is not None else int(cur.mark or 0)
    found = CF.changes(
        events,
        base,
        exclude_agent=reader,
        relevant_to=_masters_lanes(repo, reader, relevant_to),
        binding_kinds=_binding_kinds(),
        clean=_clean(cfg),
    )
    found.extend(lane_milestones(repo, events, cfg, reader, base))
    room = max(0, cfg.changes.brief_max_lines - len(found))  # one budget for every kind of line
    found.extend(
        CF.item_transitions(events, base, exclude_agent=reader, clean=_clean(cfg), limit=room)
    )
    return found, mark, sizes, cur


def lane_milestones(
    repo: Path, events: list[Event], cfg: Config, reader: str, since: int
) -> list[CF.Entry]:
    """The controller's concise lane reports for both implicit and explicit change doors."""
    clean = _clean(cfg)
    return [
        CF.lane_milestone(report, clean) for report in NT.milestones(repo, events, reader, since)
    ]


def _masters_lanes(
    repo: Path, reader: str, inner: Callable[[CF.Entry], bool] | None
) -> Callable[[CF.Entry], bool]:
    """``inner`` with a lane's end kept only for the master that started it (P-spawn.notify)."""
    lanes = NT.masters(repo)

    def keep(e: CF.Entry) -> bool:
        if e.kind == NT.KIND:
            return NT.is_masters(e, reader, lanes)
        return inner(e) if inner is not None else True

    return keep


def start_cursor(repo: Path, log, reader: str) -> bool:
    """Start ``reader``'s change cursor NOW if it has none (P-spawn.notify): a master that spawns a
    lane before any door met it would otherwise start its cursor past that lane's end and never
    hear it. True when a cursor was started; an existing cursor is never moved."""
    if not reader or not SN.read(repo, reader).fresh:
        return False
    # sizes first: an append after them leaves them stale, so the next door reads again. An end
    # that lands between the two reads is not this reader's: spawn --run starts the cursor before
    # it starts its own lane, and a master with an earlier lane already has a cursor (returned
    # above; seen.start re-checks under the lock)
    sizes = _sizes(log)
    return SN.start(repo, reader, _mark_of(log.read_all()), sizes)


def _held_globs(st, cfg: Config, reader: str) -> list[str]:
    out: list[str] = []
    for lease in st.active_leases(CLOCK.wall(), cfg.lease.grace_s).values():
        if lease.holder == reader:
            out.extend(lease.globs)
    return out


def _record_globs(st, e: CF.Entry) -> list[str] | None:
    """The globs a changed record is scoped to; None when it applies everywhere or is unknown."""
    if e.kind == "decision":
        d = st.decisions.get(e.id)
        return list(d.globs) if d is not None and d.globs else None
    rec = st.defs.get(def_key(e.kind, e.id))
    if rec is None:
        return None
    globs = rec.fields.get("globs")
    return [str(g) for g in globs] if isinstance(globs, list) and globs else None


def relevance(
    st,
    cfg: Config,
    reader: str,
    path: str = "",
    globs: list[str] | None = None,
    *,
    repo: Path,
):
    """A predicate: does the change's record apply to the reader's held item, the path being
    edited, or everywhere (no globs)? ``globs`` overrides the held item's."""
    mine = list(globs) if globs is not None else _held_globs(st, cfg, reader)
    shared = list(cfg.lease.shared_globs)
    lanes = NT.masters(repo)

    def keep(e: CF.Entry) -> bool:
        if e.kind == NT.KIND:  # a lane's end is its master's to hear, nobody else's
            return NT.is_masters(e, reader, lanes)
        theirs = _record_globs(st, e)
        if theirs is None:
            return True
        if path and conflicts([path], theirs, shared):
            return True
        return bool(mine) and bool(conflicts(mine, theirs, shared))

    return keep


def operator_line(st) -> str:
    """The operator's count of agent weakenings awaiting acknowledgement; '' when none."""
    n = sum(1 for rec in st.defs.values() if getattr(rec, "weakening", ""))
    return (
        f"{n} agent change{'s' if n != 1 else ''} await{'' if n != 1 else 's'} your acknowledgement: `ddflow changes --weakening`"
        if n
        else ""
    )


def brief_section(repo: Path, log, cfg: Config, st, reader: str, *, dry_run: bool = False) -> str:
    """The brief's ``Changed since you last looked`` section ('' when there is nothing, the
    feed is off, or the reader is fresh). Advances the cursor to what it listed."""
    if not cfg.changes.enabled or not reader:
        return ""
    found, mark, sizes, cur = pending(repo, log, cfg, reader)
    if cur.fresh:
        if not dry_run:
            SN.advance(repo, reader, mark, sizes)
        return ""
    if not found:
        if not dry_run and cur.sizes != sizes:
            SN.advance(repo, reader, mark, sizes)
        return ""
    found = _unshown(found, cur)
    if not found:
        return ""
    head = f"\n## Changed since you last looked ({len(found)})\n{PV.DATA_RULE}"
    text = _cut(_lines(found, cfg.changes.brief_max_lines), head, cfg.session.brief_max_tokens // 4)
    if not dry_run:
        _ack(repo, reader, cur, found, text, mark, sizes)
    return text + "\n"


def claim_section(repo: Path, log, cfg: Config, st, item: str, reader: str) -> str:
    """The BINDING changes under ``item`` since it was last started: records that apply to
    its globs (or everywhere), by anyone but the claimant. '' when none."""
    if not cfg.changes.enabled or item not in st.items:
        return ""
    globs = list(st.items[item].globs or [])
    events = log.read_all()
    last = max(
        (
            e.lamport
            for e in events
            if e.subject == item and e.kind in ("lease.released", "lease.expired", "item.completed")
        ),
        default=0,
    )
    found = [
        e
        for e in CF.changes(
            events,
            last,
            exclude_agent=reader,
            relevant_to=relevance(st, cfg, reader, globs=globs, repo=repo),
            binding_kinds=_binding_kinds(),
            clean=_clean(cfg),
        )
        if e.binding
    ]
    if not found:
        return ""
    head = f"## Changed under this item ({len(found)})\n{PV.DATA_RULE}"
    return (
        _cut(_lines(found, cfg.changes.brief_max_lines), head, cfg.session.brief_max_tokens // 4)
        + "\n"
    )


def _written_at(path: Path) -> list[float]:
    """When the file was last written to: both times, for one of them is the creation time on
    some systems. Empty: it is gone."""
    try:
        st = path.stat()
    except OSError:
        return []
    return [st.st_mtime, st.st_ctime]


def _hash_of(path: Path, size: int) -> str:
    """The digest of the file's first ``size`` bytes; "" when it cannot be read or is shorter."""
    h = hasher()
    try:
        with path.open("rb") as fh:
            while size and (block := fh.read(min(size, _BLOCK))):
                h.update(block)
                size -= len(block)
    except OSError:
        return ""
    return "" if size else h.hexdigest()


def _kept_shards(cur: SN.Seen) -> dict[str, list[Any]]:
    """What the cursor kept of each shard (`_shards_now`); a row of another form is not kept."""
    raw = cur.extra.get("shards")
    rows = raw.items() if isinstance(raw, dict) else ()
    form = [int, list, str]
    return {n: row for n, row in rows if isinstance(row, list) and [type(x) for x in row] == form}


def _shards_now(log, sizes: tuple[tuple[str, int], ...], cur: SN.Seen) -> dict[str, Any]:
    """Of each shard: its size, when it was written to, and the digest of all its bytes. Take it
    before the read it describes. Only a shard that was written to since is read for it."""
    old, out, now = _kept_shards(cur), {}, CLOCK.wall()
    for name, size in sizes:
        at = _written_at(log.dir / name)
        if at and max(at) > now - SETTLED_S:
            at = []  # it may be written to again within what the file system counts as one moment
        row = old.get(name)
        same = bool(at) and row is not None and row[:2] == [size, at]
        out[name] = row if same else [size, at, _hash_of(log.dir / name, size)]
    return out


def _appended(log, cur: SN.Seen, sizes: tuple[tuple[str, int], ...]) -> list[Event] | None:
    """The events written since the cursor; None unless every shard was only appended to."""
    was, now, kept = dict(cur.sizes), dict(sizes), _kept_shards(cur)
    if not was or not was.keys() <= now.keys():
        return None  # a backlog is being drained, or a shard is gone
    tail = since(log.dir, {n: was.get(n, 0) for n, size in sizes if was.get(n, 0) != size})

    def held(name: str, size: int) -> bool:
        seen, at, digest = kept.get(name, [None, [], ""])
        if seen != size:
            return False  # a door that keeps nothing moved the cursor
        path = log.dir / name
        untouched = now[name] == size and bool(at) and at == _written_at(path)
        return untouched or (bool(digest) and digest == _hash_of(path, size))

    # asked after the read, so that a merge meanwhile shows too
    return tail if all(held(n, size) for n, size in was.items()) else None


def _lanes_of(events: Iterable[Event], reader: str) -> list[str]:
    """The lanes ``reader`` launched by a note of its own."""
    routes = (NT._native_route(e) for e in events if e.agent == reader)
    return sorted({route.lane for route in routes if route is not None})


def _launched_by(repo: Path, cur: SN.Seen, reader: str, actors: set[str]) -> bool:
    """Whether ``reader`` may have launched one of ``actors``: by a note, as the last whole read
    found them, or as the lane registry has it. A note among newer lines is a change itself."""
    lanes = cur.extra.get("lanes")
    if not isinstance(lanes, list):
        return bool(actors)
    masters = NT.masters_of(repo, [], actors) if actors else {}
    return bool(actors & set(lanes) or {reader, NT.UNREADABLE} & set(masters.values()))


def _nothing_for(
    repo: Path, log, cfg: Config, reader: str, cur: SN.Seen, sizes: tuple[tuple[str, int], ...]
) -> int | None:
    """The mark to move to when no line appended since the last look can be a change for
    ``reader``; None when one may be, or when that cannot be told from those lines alone (the
    log is then read whole). The price is a read of what was appended, not of the log."""
    if (tail := _appended(log, cur, sizes)) is None:
        return None
    seen = int(cur.mark or 0)
    found = CF.changes(
        tail,
        seen,
        exclude_agent=reader,
        relevant_to=_masters_lanes(repo, reader, None),
        binding_kinds=_binding_kinds(),
        clean=_clean(cfg),
    )
    if any(e.binding or not cfg.changes.inject_binding_only for e in found):
        return None
    # a step of a lane is news to who launched it, by a note that may be older than these lines
    actors = {e.agent for e in tail if e.kind in NT._MILESTONES}
    if NT.milestones(repo, tail, reader, seen) or _launched_by(repo, cur, reader, actors):
        return None
    return max(seen, _mark_of(tail))


def push(
    repo: Path, log, cfg: Config, reader: str, *, path: str = "", st: Any = None, who: str = ""
) -> str:
    """What a hook or an MCP reply adds for ``reader`` now: binding, relevant, undelivered
    changes, throttled by ``[changes].min_interval_s``. '' when there is nothing (the common
    case: one cursor read, one ``stat`` per shard). Advances the cursor on a non-empty return."""
    if not cfg.changes.enabled or not reader:
        return ""
    cur = SN.read(repo, reader)
    now = CLOCK.wall()
    if not cur.fresh and now - cur.pushed_at < cfg.changes.min_interval_s:
        return ""
    sizes = _sizes(log)
    if not cur.fresh and cur.sizes == sizes:
        return ""
    kept = {
        "shards": _shards_now(log, sizes, cur)
    }  # before any read: a line written after it is then met again
    if cur.fresh:  # first call of a reader the brief never met: start now, push nothing
        events = log.read_all()
        kept["lanes"] = _lanes_of(events, reader)
        SN.advance(repo, reader, _mark_of(events), sizes, extra=kept)
        return ""
    if (mark := _nothing_for(repo, log, cfg, reader, cur, sizes)) is not None:
        SN.advance(repo, reader, mark, sizes, extra=kept)
        return ""
    events = log.read_all()
    kept["lanes"] = _lanes_of(events, reader)
    mark = _mark_of(events)
    if st is None:
        st = fold(events, strict=False)
    found = [
        e
        for e in CF.changes(
            events,
            int(cur.mark or 0),
            exclude_agent=reader,
            relevant_to=relevance(st, cfg, reader, path=path, repo=repo),
            binding_kinds=_binding_kinds(),
            clean=_clean(cfg),
        )
        if e.binding or not cfg.changes.inject_binding_only
    ]
    found.extend(lane_milestones(repo, events, cfg, reader, int(cur.mark or 0)))
    found = _unshown(found, cur)
    if not found:
        # nothing to deliver: the mark moves, the throttle does not
        SN.advance(repo, reader, mark, sizes, extra=kept)
        return ""
    n = sum(e.binding for e in found)
    head = f"ddflow: {len(found)} change{'s' if len(found) != 1 else ''} since your last look ({n} binding). {PV.DATA_RULE}"
    text = _cut(_lines(found, cfg.changes.brief_max_lines), head, cfg.changes.hook_max_tokens)
    _ack(repo, reader, cur, found, text, mark, sizes, kept)
    return text


def mcp_note(repo: Path, log, cfg: Config, reader: str) -> str:
    """One MCP ``note:`` for a harness with no usable hook: the count and the command; the
    cursor advances, so the note appears once per change set."""
    text = push(repo, log, cfg, reader)
    if not text:
        return ""
    head = text.splitlines()[0].split(". ", 1)[0]
    # a lane's end is the master's own news: its fenced line comes with the note (P-spawn.notify),
    # since the cursor already moved past it and `ddflow changes` would not show it again
    lanes = [ln for ln in text.splitlines()[1:] if f'kind="{NT.KIND}"' in ln]
    tail = ("\n" + PV.DATA_RULE + "\n" + "\n".join(lanes)) if lanes else ""
    return f"{head}. Read them with `ddflow changes`.{tail}"
