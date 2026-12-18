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

from collections.abc import Callable, Mapping
from typing import Any

from ...core import clock
from .. import gates as G
from .. import mainwatch as MW
from ..gates import stale_head as SH

#: The lines of the default text: a coordinator reads it every hour (`--lines` changes it).
DEFAULT_LINES = 60
#: The failures a part can raise that mean "this source could not be read".
READ_ERRORS = (OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError)
_MERGE_KINDS = ("worktree.merged", "pr.merged", "merge.reconciled")
_BAD = ("failed", "unavailable")
_ORDER = ("critical", "high", "medium", "low", "unspecified")


def gate_rows(ctx: Any, item_id: str) -> dict[str, Any]:
    """One running item's gates: each recorded outcome, and how many are stale, failed or hold
    untriaged findings. A gate not yet recorded is ``pending``. Stale needs git: when git
    cannot say, ``stale_unknown`` says so instead of counting zero."""
    it = ctx.st.items[item_id]
    order = G.pipeline_for(it, ctx.cfg)
    names = [g for g in order if g in it.gates]
    rows = [{"gate": g, "outcome": it.gates[g].outcome} for g in names]
    untriaged = 0
    for g in names:
        counts = G.triage_counts(it, g) or {}
        untriaged += int(counts.get("untriaged", 0))
    stale: list[str] = []
    unknown = False
    try:
        for line in SH.stale_gate_blockers(
            ctx.repo,
            ctx.cfg,
            ctx.st,
            item_id,
            it.branch,
            it.base or MW.base_branch(ctx.repo, ctx.cfg),
        ):
            stale.append(line.partition(" evidence")[0])
    except READ_ERRORS:
        unknown = True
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


def running(ctx: Any, cap: int = 0) -> list[dict[str, Any]]:
    """The gates of the running items. At most ``cap`` are inspected (each costs git calls); the
    rest are listed with ``skipped`` so the work is bounded and the cut is visible (0: all)."""
    grace = ctx.cfg.lease.grace_s
    # a lapsed lease is a stale lane: its gates are what the coordinator wants most
    held = {**ctx.st.expired_leases(ctx.now, grace), **ctx.st.active_leases(ctx.now, grace)}
    ids = [i for i in sorted(held) if i in ctx.st.items and not ctx.st.items[i].removed]
    rows = [gate_rows(ctx, i) for i in (ids[:cap] if cap > 0 else ids)]
    rows += [{"item": i, "skipped": True} for i in (ids[cap:] if cap > 0 else [])]
    return rows


def merges(ctx: Any) -> list[dict[str, Any]]:
    """The merges landed since ``ctx.since``, oldest first, each item once (its last merge)."""
    seen: dict[str, dict[str, Any]] = {}
    for e in ctx.recent:
        if e.kind in _MERGE_KINDS and e.kind != "merge.reconciled":
            seen.pop(e.subject, None)  # a later merge of the item moves it to its new place
            sha = str(e.data.get("sha") or e.data.get("merge_sha") or "")
            seen[e.subject] = {"item": e.subject, "sha": sha[:12], "at": e.ts, "by": e.agent}
    return list(seen.values())


def _try(name: str, build: Callable[[Any], Any], ctx: Any, bad: list[dict[str, str]]) -> Any:
    try:
        return build(ctx)
    except READ_ERRORS as exc:
        bad.append({"part": name, "reason": f"{type(exc).__name__}: {exc}"})
        return None


def collect(ctx: Any, parts: Mapping[str, Callable[[Any], Any]], rows: int = 0) -> dict[str, Any]:
    """The report as data. ``parts``: lanes, main, approvals, bugs (delta section builders,
    each returning an object with ``data`` and ``lines``)."""
    bad: list[dict[str, str]] = []
    got = {n: _try(n, b, ctx, bad) for n, b in parts.items()}
    lanes = got.get("lanes")
    approvals = got.get("approvals")
    bugs = got.get("bugs")
    main = got.get("main")
    run = _try("running", lambda c: running(c, rows), ctx, bad)
    if run and any(r.get("stale_unknown") for r in run):
        bad.append({"part": "stale gates", "reason": "git could not say"})
    landed = _try("merges", merges, ctx, bad)
    ldata = lanes.data if lanes else {}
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
        "approvals": (approvals.data.get("rows", []) if approvals else None),
        "running": run,
        "bugs": (bugs.data.get("new", []) if bugs else None),
        "merges": landed,
        "unreadable": bad,
    }


def _lane_line(r: Mapping[str, Any]) -> str:
    return (
        f"[{r['state']}] {r['name']} on {r['item'] or '-'} step {r['step'] or '-'} "
        f"for {clock.fmt_age(r['for_s'], 'm')}"
    )


def _gate_line(r: Mapping[str, Any]) -> str:
    if r.get("skipped"):
        return f"{r['item']}: gates not inspected (over the row cap)"
    done = " ".join(f"{g['gate']}={g['outcome']}" for g in r["gates"]) or "no gate recorded"
    stale = "?" if r["stale_unknown"] else str(len(r["stale"]))
    pend = f" pending {len(r['pending'])}" if r["pending"] else ""
    head = f"{r['item']} ({r['holder'] or '-'}): stale {stale}, failed {r['failed']}, "
    return f"{head}untriaged {r['untriaged']}{pend}: {done}"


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
    """The fixed text shape: one headed block per part, each cut to ``cap_each`` rows with the
    rest counted, the whole to ``max_lines`` (the last line says how many were left out)."""
    out = [f"# coordinator report since {data['since']} (now {data['now']})"]

    def block(title: str, rows: list[str] | None, head: str = "") -> None:
        rows = None if rows is None else [" ".join(r.split()) for r in rows]
        if rows is None:
            out.append(f"{title}: unreadable")
            return
        out.append(f"{title}: {head or len(rows)}" if (head or rows) else f"{title}: none")
        out.extend(f"  {r}" for r in rows[:cap_each])
        if len(rows) > cap_each:
            out.append(f"  +{len(rows) - cap_each} more")

    lane_block(data["lanes"], block)
    out.append(
        f"Main: {' '.join(str(data['main']).split())}"
        if data["main"] is not None
        else "Main: unreadable"
    )
    appr = data["approvals"]
    block(
        "Waiting for a person",
        None
        if appr is None
        else [
            f"{a['id']} {a['type']} by {a['by']}: "
            + (f"`{a['verb']}` {a['subject']}" if a["verb"] else a.get("subject", ""))
            for a in appr
        ],
    )
    block(
        "Running items",
        None if data["running"] is None else [_gate_line(r) for r in data["running"]],
    )
    block(
        "New bugs",
        None
        if data["bugs"] is None
        else [f"[{b['severity']}] {b['id']}: {b['title']}" for b in data["bugs"]],
    )
    block(
        "Merged",
        None
        if data["merges"] is None
        else [f"{m['item']} {m['sha'] or '-'} at {m['at']}" for m in data["merges"]],
    )
    bad = data["unreadable"]
    out.append(
        "Could not read: "
        + " ".join("; ".join(f"{b['part']} ({b['reason']})" for b in bad).split())
        if bad
        else "Could not read: nothing"
    )
    if max_lines > 0 and len(out) > max_lines:
        # the last line (what could not be read) is never the one cut
        left = len(out) - (max_lines - 2)
        out = [*out[: max_lines - 2], f"(+{left} more lines; raise --lines)", out[-1]]
    return "\n".join(out) + "\n"
