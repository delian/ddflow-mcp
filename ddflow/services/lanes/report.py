"""The coordinator's hourly check as one bounded read: `ddflow coordinator-report` (AA-coordinator-report).

Composes what `ddflow delta` already builds (lanes, main, approvals, new bugs) with the two things
a control session still scanned the log for by hand: the gates of each RUNNING item in one line
each (stale, failed and untriaged counts) and the merges that landed since a time. Nothing here
writes, waits or reads more than the one folded log; a part that cannot be read is named in
``unreadable``, never shown as empty.

The builders are injected (``parts``): the API layer owns the delta sections, a service never
imports it. ``ctx`` is the delta context (repo, cfg, st, now, since, events, recent, quote).

Ports and adapters: no new port. Reused: the clock (`adapters.clock`, read by the surface), the
event log and state (`api._base._load`), git through `services.gates.stale_head` (the stale-gate
check). New: this service (collect and render, pure over its inputs) and the declared surface
`surfaces/declared/lanes_report.py`, the only place that loads and injects.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from ...adapters import git as GIT
from ...core import clock
from ...core.bookkeeping import LOG_LAYER
from .. import gates as G
from .. import mainwatch as MW
from ..approvals import view as V
from ..completion import changed_paths
from ..gates import stale_head as SH
from ..orchestrator import _pending_by_item as pending_by_item
from .ledger import _mid_gates as mid_gates
from .ledger import _next_gate as next_gate

#: The lines of the default text: a coordinator reads it every hour (`--lines` changes it).
DEFAULT_LINES = 60
#: Commits read from the base branch = ``rows`` x this; ids a "not inspected" row names = ``rows``.
GIT_PER_ROW = 8
#: The failures a part can raise that mean "this source could not be read".
READ_ERRORS = (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError)
_MERGE_KINDS = ("worktree.merged", "pr.merged", "merge.reconciled")
_BAD = ("failed", "unavailable")
_ORDER = ("critical", "high", "medium", "low", "unspecified")


class _Own:
    """Each item's place in ITS pipeline, asked as `show` asks: by the paths it changed, so a
    documents-only item is not measured against the gates of a code change (Bf1f2231931). One
    per report: the gate definitions and each item are read once, however many parts name it."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.defs = G.load_gates(ctx.repo, ctx.cfg)
        self.read: dict[str, G.GateStatus] = {}

    def of(self, item_id: str) -> G.GateStatus:
        if item_id not in self.read:
            c, it = self.ctx, self.ctx.st.items[item_id]
            diff = partial(changed_paths, c.repo, it)
            self.read[item_id] = G.status(c.st, c.cfg, item_id, self.defs, diff=diff, repo=c.repo)
        return self.read[item_id]


def _lane_steps(own: _Own, lanes: dict[str, Any], limit: int) -> int:
    """Put the step of ``own`` into the lane rows; how many rows were left as they are because
    ``limit`` items were read. The lane ledger reads no git, so its next gate is the one of the
    declared pipeline; a gate that is running now, and a last event, stay."""
    ctx, left = own.ctx, 0
    in_flight = mid_gates(ctx.events)
    for part in ("live", "stale", "stopped_unfinished"):
        rows = []
        for r in lanes.get(part, []):
            it = ctx.st.items.get(r["item"])
            derived = (
                it is not None
                and not in_flight.get((r["name"], r["item"]))
                and r["step"] == next_gate(it, ctx.cfg)
            )
            if derived and it.id not in own.read and len(own.read) >= limit:
                derived, left = False, left + 1
            rows.append({**r, "step": own.of(it.id).current or ""} if derived else r)
        lanes[part] = rows
    return left


def _stale(ctx: Any, it: Any) -> tuple[list[str], bool]:
    """The gates of ``it`` whose evidence is stale, and whether git could not say."""
    stale: list[str] = []
    try:
        if it.branch and not GIT.run(ctx.repo, "rev-parse", "--verify", "-q", it.branch).ok:
            raise OSError(f"branch {it.branch} not found")
        for line in SH.stale_gate_blockers(
            ctx.repo,
            ctx.cfg,
            ctx.st,
            it.id,
            it.branch,
            it.base or MW.base_branch(ctx.repo, ctx.cfg),
        ):
            stale.append(line.partition(" evidence")[0])
    except READ_ERRORS:
        return stale, True
    return stale, False


def gate_rows(ctx: Any, item_id: str, own: _Own | None = None) -> dict[str, Any]:
    """One running item's gates: each recorded outcome, and how many are stale, failed or hold
    untriaged findings. A gate not yet recorded is ``pending``. Stale needs git: when git
    cannot say, ``stale_unknown`` says so instead of counting zero."""
    it = ctx.st.items[item_id]
    place = (own or _Own(ctx)).of(item_id)
    order = [g for g in place.pipeline if g not in place.not_applicable]
    names = [g for g in order if g in it.gates] + [g for g in it.gates if g not in order]
    rows = [{"gate": g, "outcome": it.gates[g].outcome} for g in names]
    untriaged = 0
    for g in names:
        counts = G.triage_counts(it, g) or {}
        untriaged += int(counts.get("untriaged", 0))
    stale, unknown = _stale(ctx, it)
    return {
        "item": item_id,
        "holder": it.lease.holder if it.lease else "",
        "gates": rows,
        "pending": [g for g in order if g not in it.gates],
        "stale": stale,
        "stale_unknown": unknown,
        "failed": sum(1 for r in rows if r["outcome"] in _BAD),
        "untriaged": untriaged,
    }


def running(ctx: Any, cap: int = 0, own: _Own | None = None) -> list[dict[str, Any]]:
    """The gates of the running items. At most ``cap`` are inspected (each costs git calls); the
    rest are listed with ``skipped`` so the work is bounded and the cut is visible (0: all)."""
    grace = ctx.cfg.lease.grace_s
    # a lapsed lease is a stale lane: its gates are what the coordinator wants most
    lapsed = ctx.st.expired_leases(ctx.now, grace)
    held = {**lapsed, **ctx.st.active_leases(ctx.now, grace)}
    # lapsed first, so the row cap never drops the stale lanes for live ones
    ids = [
        i
        for i in sorted(held, key=lambda i: (i not in lapsed or i not in held, i))
        if i in ctx.st.items and not ctx.st.items[i].removed
    ]
    cap = max(cap, 0)
    own = own or _Own(ctx)
    rows = [gate_rows(ctx, i, own) for i in (ids[:cap] if cap else ids)]
    # the cut is one row in the text: the ids not inspected, never a row hidden past the cap
    if cap and len(ids) > cap:
        rest = ids[cap:]
        named = ", ".join(rest[:cap]) + (f" +{len(rest) - cap} more" if len(rest) > cap else "")
        rows.append({"item": named, "skipped": True, "count": len(rest)})
    return rows


def merges(ctx: Any, cap: int = 0, bad: list[dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """The merges landed since ``ctx.since``, oldest first, each item once (its last merge)."""
    seen: dict[str, dict[str, Any]] = {}
    known: set[str] = set()  # every event-backed sha, not only each item's last
    for e in ctx.recent:
        if e.kind in _MERGE_KINDS and e.kind != "merge.reconciled":
            seen.pop(e.subject, None)  # a later merge of the item moves it to its new place
            sha = str(e.data.get("sha") or e.data.get("merge_sha") or "")
            if sha:
                known.add(sha[:12])
            seen[e.subject] = {"item": e.subject, "sha": sha[:12], "at": e.ts, "by": e.agent}
    try:
        git = _git_landings(ctx, max(cap, 1) * GIT_PER_ROW)
    except READ_ERRORS as exc:  # the event rows read fine: only the git ones are lost
        if not seen or bad is None:
            raise  # no collector to name the loss, or nothing to show: never a silent "none"
        git = []
        if bad is not None:
            bad.append({"part": "git merges", "reason": f"{type(exc).__name__}: {exc}"})
    cut = [r for r in git if r.get("cut")]
    own = [r for r in git if not r.get("cut")]
    own = [
        r for r in own if not any(r["sha"].startswith(k) or k.startswith(r["sha"]) for k in known)
    ]
    # oldest first across both sources (ISO times with an offset: compare as instants)
    rows = sorted([*seen.values(), *own], key=lambda r: clock.epoch(r["at"], default=0.0))
    return [*rows, *cut]


def last_merges(ctx: Any, n: int) -> list[dict[str, Any]]:
    """The last ``n`` merges in the log, whatever the window, oldest first, each item once
    (its last merge). Event-backed only: no git subprocess, but reading the log can still raise
    (`collect` reports that through ``unreadable``)."""
    seen: dict[str, dict[str, Any]] = {}
    for e in ctx.events:
        if e.kind in _MERGE_KINDS and e.kind != "merge.reconciled":
            seen.pop(e.subject, None)
            sha = str(e.data.get("sha") or e.data.get("merge_sha") or "")
            seen[e.subject] = {"item": e.subject, "sha": sha[:12], "at": e.ts, "by": e.agent}
    return list(seen.values())[-max(n, 0) :] if n > 0 else []


def watched(
    ctx: Any, ids: list[str], cap: int = 0, own: _Own | None = None
) -> list[dict[str, Any]]:
    """One row per chosen item: state, gate step, holder, heartbeat age, its last merge and the
    approvals waiting for a person on it. An unknown id is a row (``found`` false), never
    fatal. At most ``cap`` rows (0: all); the cut is one ``skipped`` row naming what was left."""
    ids = list(dict.fromkeys(i for i in ids if i))
    shown = ids[:cap] if cap > 0 else ids
    # the orchestrator's own rule (a command approval's item is in its canon, a question's is
    # its subject): questions AND command approvals, pending only
    waiting = {i: [r["id"] for r in rows] for i, rows in pending_by_item(ctx.st, ctx.now).items()}
    landed = {m["item"]: m for m in last_merges(ctx, 10**9)}
    own = own or _Own(ctx)
    rows: list[dict[str, Any]] = []
    for i in shown:
        it = ctx.st.items.get(i)
        if it is None or it.removed:
            rows.append({"item": i, "found": False})
            continue
        lease = it.lease
        merged = landed.get(i) or {}
        rows.append(
            {
                "item": i,
                "found": True,
                "state": it.state,
                "step": own.of(i).current or "",
                "holder": lease.holder if lease else "",
                "heartbeat_age_s": round(ctx.now - lease.renewed_at) if lease else None,
                "merge_sha": merged.get("sha", ""),
                "merged_at": merged.get("at", ""),
                "approvals": waiting.get(i, []),
            }
        )
    if cap > 0 and len(ids) > cap:
        rest = ids[cap:]
        named = ", ".join(rest[:cap]) + (f" +{len(rest) - cap} more" if len(rest) > cap else "")
        rows.append({"item": named, "skipped": True, "count": len(rest)})
    return rows


def _git_landings(ctx: Any, limit: int) -> list[dict[str, Any]]:
    """Commits that reached the base branch since ``ctx.since`` outside the event log (a direct
    merge or commit): the first-parent log, event-log-only commits excluded by pathspec. Raises
    OSError when git cannot answer, so the part is named unreadable."""
    base = MW.base_branch(ctx.repo, ctx.cfg)
    r = GIT.run(
        ctx.repo,
        "log",
        "--first-parent",
        "--reverse",
        f"--max-count={limit + 1}",
        f"--since=@{math.ceil(ctx.since)}",
        "--format=%h%x09%cI%x09%s",
        base,
        "--",
        ".",
        *(f":(exclude){path.rstrip('/')}" for path in LOG_LAYER),
    )
    if not r.ok:
        raise OSError(f"git log {base}: {r.err.strip()[:120]}")
    out = []
    for line in r.out.splitlines():
        sha, _, rest = line.partition("\t")
        at, _, subject = rest.partition("\t")
        out.append({"item": f"git: {subject[:60]}", "sha": sha, "at": at, "by": ""})
    if len(out) > limit:  # one more than asked: only then is something older left out
        out = out[1:]  # --reverse: the oldest of the window is the one dropped
        out.append(
            {
                "item": f"git: newest {limit} only, older not listed",
                "sha": "",
                "at": "",
                "by": "",
                "cut": True,
            }
        )
    return out


def _try(name: str, build: Callable[[Any], Any], ctx: Any, bad: list[dict[str, str]]) -> Any:
    try:
        return build(ctx)
    except READ_ERRORS as exc:
        bad.append({"part": name, "reason": f"{type(exc).__name__}: {exc}"})
        return None


def collect(
    ctx: Any,
    parts: Mapping[str, Callable[[Any], Any]],
    rows: int = 0,
    items: list[str] | None = None,
    last: int = 0,
) -> dict[str, Any]:
    """The report as data. ``parts``: lanes, main, approvals, bugs (delta section builders,
    each returning an object with ``data`` and ``lines``)."""
    rows = rows if rows > 0 else max(int(ctx.cfg.delta.rows), 1)  # never an unbounded inspection
    bad: list[dict[str, str]] = []
    got = {n: _try(n, b, ctx, bad) for n, b in parts.items()}
    lanes = got.get("lanes")
    approvals = got.get("approvals")
    bugs = got.get("bugs")
    main = got.get("main")
    own = _try("gate definitions", _Own, ctx, bad)
    run = _try("running", lambda c: running(c, rows, own), ctx, bad)
    if run and any(r.get("stale_unknown") for r in run):
        bad.append({"part": "stale gates", "reason": "git could not say"})
    if last > 0:  # the last N merges, not a window: one cheap read of the log
        landed = _try("merges", lambda c: last_merges(c, last), ctx, bad)
    else:
        landed = _try("merges", lambda c: merges(c, rows, bad), ctx, bad)
    watch = _try("items", lambda c: watched(c, items, rows, own), ctx, bad) if items else None
    ldata = dict(lanes.data) if lanes else {}
    if own and ldata:
        left = _try("lane steps", lambda _c: _lane_steps(own, ldata, rows * GIT_PER_ROW), ctx, bad)
        if left:
            why = f"{left} lane(s) over the bound show the next gate of a code change"
            bad.append({"part": "lane steps", "reason": why})
    waiting = approvals.data.get("rows", []) if approvals else None
    if waiting:
        _with_text(ctx, waiting, bad)
    return {
        "since": clock.iso_at(ctx.since, timespec="seconds"),
        "now": clock.iso_at(ctx.now, timespec="seconds"),
        "lanes": {
            "live": ldata.get("live", []),
            "stale": ldata.get("stale", []),
            "stopped_unfinished": ldata.get("stopped_unfinished", []),
            "finished": ldata.get("other_by_state", {}),
        }
        if lanes
        else None,
        "main": ((main.lines[0] if main.lines else "(no state line)") if main else None),
        "approvals": waiting,
        "running": run,
        "items": watch,
        "bugs": (bugs.data.get("new", []) if bugs else None),
        "merges": landed,
        "unreadable": bad,
    }


def _with_text(ctx: Any, rows: list[dict[str, Any]], bad: list[dict[str, str]]) -> None:
    """A question's own words (the delta row only carries its subject), cleaned to one line."""
    try:
        words = {r["id"]: r["text"] for r in V.waiting_for_a_person(ctx.st, ctx.now)}
    except READ_ERRORS as exc:
        bad.append({"part": "question text", "reason": f"{type(exc).__name__}: {exc}"})
        return
    for r in rows:
        r["text"] = ctx.quote(words.get(r["id"], ""))


def _lane_line(r: Mapping[str, Any]) -> str:
    return (
        f"[{r['state']}] {r['name']} on {r['item'] or '-'} step {r['step'] or '-'} "
        f"for {clock.fmt_age(r['for_s'], 'm')}"
    )


def _watch_line(r: Mapping[str, Any]) -> str:
    if r.get("skipped"):
        return f"not shown (over the row cap): {r['item']}"
    if not r["found"]:
        return f"{r['item']} unknown (no such item)"
    beat = "-" if r["heartbeat_age_s"] is None else clock.fmt_age(r["heartbeat_age_s"], "m")
    line = (
        f"{r['item']} [{r['state']}] step {r['step'] or '-'} holder {r['holder'] or '-'} "
        f"heartbeat {beat}"
    )
    if r["merged_at"]:
        line += f" merged {r['merge_sha'] or '-'} at {r['merged_at']}"
    if r["approvals"]:
        line += f" waiting on a person: {', '.join(r['approvals'])}"
    return line


def _gate_line(r: Mapping[str, Any]) -> str:
    if r.get("skipped"):
        return f"not inspected (over the row cap): {r['item']}"
    done = " ".join(f"{g['gate']}={g['outcome']}" for g in r["gates"]) or "no gate recorded"
    stale = "?" if r["stale_unknown"] else str(len(r["stale"]))
    pend = f" pending {len(r['pending'])}" if r["pending"] else ""
    head = f"{r['item']} ({r['holder'] or '-'}): stale {stale}, failed {r['failed']}, "
    return f"{head}untriaged {r['untriaged']}{pend}: {done}"


def watch_block(watch: list[dict[str, Any]] | None, block: Callable[..., None]) -> None:
    if watch is None:
        return
    block(
        "Watched items",
        [_watch_line(r) for r in watch if not r.get("skipped")],
        str(sum(r.get("count", 1) for r in watch)),
        tuple(_watch_line(r) for r in watch if r.get("skipped")),
    )


def lane_block(lanes: Mapping[str, Any] | None, block: Callable[..., None]) -> None:
    if lanes is None:
        block("Lanes", None)
        return
    rows = [_lane_line(r) for r in (*lanes["stopped_unfinished"], *lanes["stale"], *lanes["live"])]
    folded = sum(lanes["finished"].values())
    head = f"{len(lanes['live'])} live, {len(lanes['stale'])} stale"
    head += f", {len(lanes['stopped_unfinished'])} stopped unfinished"
    head += f", {folded} finished (folded)" if folded else ""
    block("Lanes", rows, head)


def render(data: Mapping[str, Any], max_lines: int = DEFAULT_LINES, cap_each: int = 12) -> str:
    """The text: rows per part shrink (down to one) until the whole fits ``max_lines``, so a long
    part never pushes a later part out; only then are lines cut, the last one always kept."""
    lanes = data.get("lanes") or {}
    longest = max(
        [len(v) for v in data.values() if isinstance(v, list)]
        + [len(lanes.get(k) or ()) for k in ("live", "stale", "stopped_unfinished")]
        + [1]
    )
    cap_each = max(min(cap_each, longest), 1)  # no row cap above the longest part
    out = _lines(data, cap_each)
    if max_lines > 0 and len(out) > max_lines:
        # the length only falls as the cap does: find the largest cap that fits (log steps)
        low, high = 1, cap_each - 1
        while low <= high:
            mid = (low + high) // 2
            if len(_lines(data, mid)) <= max_lines:
                cap_each, low = mid, mid + 1
            else:
                high = mid - 1
        out = _lines(data, cap_each if low > 1 else 1)
    if max_lines > 0 and len(out) > max_lines:
        if max_lines == 1:
            out = [out[-1]]
        else:
            keep = max_lines - 2
            left = len(out) - keep - 1
            out = [*out[:keep], f"(+{left} more lines; raise --lines)", out[-1]]
    return "\n".join(out) + "\n"


def _row_parts(
    data: Mapping[str, Any],
) -> dict[str, tuple[str, list[str] | None, str, tuple[str, ...]]]:
    """Each plain row part as (title, rows or None when unreadable, heading, never-cut tail)."""

    def rows(key: str, line: Callable[[Any], str]) -> list[str] | None:
        return None if data[key] is None else [line(x) for x in data[key]]

    def person(a: Mapping[str, Any]) -> str:
        what = (
            f"`{a['verb']}` {a['subject']}" if a["verb"] else a.get("text") or a.get("subject", "")
        )
        return f"{a['id']} {a['type']} by {a['by']}: {what}"

    landed = data["merges"]
    cut = tuple(m["item"] for m in landed or () if m.get("cut"))
    merged = None if landed is None else [m for m in landed if not m.get("cut")]
    return {
        "approvals": ("Waiting for a person", rows("approvals", person), "", ()),
        "bugs": (
            "New bugs",
            rows("bugs", lambda b: f"[{b['severity']}] {b['id']}: {b['title']}"),
            "",
            (),
        ),
        "merges": (
            "Merged",
            None
            if merged is None
            else [f"{m['item']} {m['sha'] or '-'} at {m['at']}" for m in merged],
            "",
            cut,
        ),
    }


def _lines(data: Mapping[str, Any], cap_each: int) -> list[str]:
    """The fixed text shape: one headed block per part, each cut to ``cap_each`` rows with the
    rest counted, the whole to ``max_lines`` (the last line says how many were left out)."""
    out = [f"# coordinator report since {data['since']} (now {data['now']})"]

    def block(
        title: str,
        rows: list[str] | None,
        head: str = "",
        tail: tuple[str, ...] = (),
        newest: bool = False,
    ) -> None:
        rows = None if rows is None else [" ".join(r.split()) for r in rows]
        if rows is None:
            out.append(f"{title}: unreadable")
            return
        out.append(f"{title}: {head or len(rows)}" if (head or rows) else f"{title}: none")
        left = len(rows) - cap_each
        if newest and left > 0:  # oldest first: a cut takes the old ones (Bf3be96e685)
            out.append(f"  +{left} older")
            rows = rows[-cap_each:]
        out.extend(f"  {r}" for r in rows[:cap_each])
        if left > 0 and not newest:
            out.append(f"  +{left} more")
        out.extend(f"  {r}" for r in tail)  # a cut that must stay visible

    lane_block(data["lanes"], block)
    out.append(
        f"Main: {' '.join(str(data['main']).split())}"
        if data["main"] is not None
        else "Main: unreadable"
    )
    parts = _row_parts(data)
    block(*parts["approvals"])
    run = data["running"]
    block(
        "Running items",
        None if run is None else [_gate_line(r) for r in run if not r.get("skipped")],
        None if run is None else str(sum(r.get("count", 1) for r in run)),
        tuple(_gate_line(r) for r in run or () if r.get("skipped")),
    )
    watch_block(data.get("items"), block)
    block(*parts["bugs"])
    block(*parts["merges"], newest=True)
    bad = data["unreadable"]
    out.append(
        "Could not read: "
        + " ".join("; ".join(f"{b['part']} ({b['reason']})" for b in bad).split())
        if bad
        else "Could not read: nothing"
    )
    return out
