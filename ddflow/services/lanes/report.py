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

from ...adapters import git as GIT
from ...core import clock
from .. import gates as G
from .. import mainwatch as MW
from ..gates import stale_head as SH

#: The lines of the default text: a coordinator reads it every hour (`--lines` changes it).
DEFAULT_LINES = 60
#: The newest commits of the base branch one report reads (older ones are named as cut).
GIT_LIMIT = 100
#: The ids a "not inspected" row names before it counts the rest.
SKIP_IDS = 5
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
    lapsed = ctx.st.expired_leases(ctx.now, grace)
    held = {**lapsed, **ctx.st.active_leases(ctx.now, grace)}
    # lapsed first, so the row cap never drops the stale lanes for live ones
    ids = [
        i
        for i in sorted(held, key=lambda i: (i not in lapsed or i not in held, i))
        if i in ctx.st.items and not ctx.st.items[i].removed
    ]
    cap = max(cap, 0)
    rows = [gate_rows(ctx, i) for i in (ids[:cap] if cap else ids)]
    # the cut is one row in the text: the ids not inspected, never a row hidden past the cap
    if cap and len(ids) > cap:
        rest = ids[cap:]
        named = ", ".join(rest[:SKIP_IDS]) + (
            f" +{len(rest) - SKIP_IDS} more" if len(rest) > SKIP_IDS else ""
        )
        rows.append({"item": named, "skipped": True, "count": len(rest)})
    return rows


def merges(ctx: Any) -> list[dict[str, Any]]:
    """The merges landed since ``ctx.since``, oldest first, each item once (its last merge)."""
    seen: dict[str, dict[str, Any]] = {}
    for e in ctx.recent:
        if e.kind in _MERGE_KINDS and e.kind != "merge.reconciled":
            seen.pop(e.subject, None)  # a later merge of the item moves it to its new place
            sha = str(e.data.get("sha") or e.data.get("merge_sha") or "")
            seen[e.subject] = {"item": e.subject, "sha": sha[:12], "at": e.ts, "by": e.agent}
    rows = list(seen.values())
    known = {r["sha"] for r in rows if r["sha"]}
    rows += [
        r
        for r in _git_landings(ctx)
        if not any(r["sha"].startswith(k) or k.startswith(r["sha"]) for k in known)
    ]
    return rows


def _git_landings(ctx: Any, limit: int = GIT_LIMIT) -> list[dict[str, Any]]:
    """Commits that reached the base branch since ``ctx.since`` outside the event log (a direct
    merge or commit): the first-parent log, event-log-only commits excluded by pathspec. Raises
    OSError when git cannot answer, so the part is named unreadable."""
    base = MW.base_branch(ctx.repo, ctx.cfg)
    r = GIT.run(
        ctx.repo,
        "log",
        "--first-parent",
        "--reverse",
        f"--max-count={limit}",
        f"--since=@{int(ctx.since)}",
        "--format=%h%x09%cI%x09%s",
        base,
        "--",
        ".",
        ":(exclude).ddflow/events",
    )
    if not r.ok:
        raise OSError(f"git log {base}: {r.err.strip()[:120]}")
    out = []
    for line in r.out.splitlines():
        sha, _, rest = line.partition("\t")
        at, _, subject = rest.partition("\t")
        out.append({"item": f"git: {subject[:60]}", "sha": sha, "at": at, "by": ""})
    if len(out) >= limit:
        out.insert(
            0,
            {"item": f"git: newest {limit} only, older not listed", "sha": "", "at": "", "by": ""},
        )
    return out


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
        return f"not inspected (over the row cap): {r['item']}"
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
    """The text: rows per part shrink (down to one) until the whole fits ``max_lines``, so a long
    part never pushes a later part out; only then are lines cut, the last one always kept."""
    longest = max((len(v) for v in data.values() if isinstance(v, list)), default=1)
    cap_each = max(min(cap_each, longest), 1)  # no row cap above the longest part
    out = _lines(data, cap_each)
    while max_lines > 0 and len(out) > max_lines and cap_each > 1:
        cap_each -= 1
        out = _lines(data, cap_each)
    if max_lines > 0 and len(out) > max_lines:
        if max_lines == 1:
            out = [out[-1]]
        else:
            keep = max_lines - 2
            left = len(out) - keep - 1
            out = [*out[:keep], f"(+{left} more lines; raise --lines)", out[-1]]
    return "\n".join(out) + "\n"


def _row_parts(data: Mapping[str, Any]) -> list[tuple[str, list[str] | None]]:
    """The plain row parts in report order, each None when it could not be read."""

    def rows(key: str, line: Callable[[Any], str]) -> list[str] | None:
        return None if data[key] is None else [line(x) for x in data[key]]

    def person(a: Mapping[str, Any]) -> str:
        what = f"`{a['verb']}` {a['subject']}" if a["verb"] else a.get("subject", "")
        return f"{a['id']} {a['type']} by {a['by']}: {what}"

    return [
        ("Waiting for a person", rows("approvals", person)),
        ("New bugs", rows("bugs", lambda b: f"[{b['severity']}] {b['id']}: {b['title']}")),
        ("Merged", rows("merges", lambda m: f"{m['item']} {m['sha'] or '-'} at {m['at']}")),
    ]


def _lines(data: Mapping[str, Any], cap_each: int) -> list[str]:
    """The fixed text shape: one headed block per part, each cut to ``cap_each`` rows with the
    rest counted, the whole to ``max_lines`` (the last line says how many were left out)."""
    out = [f"# coordinator report since {data['since']} (now {data['now']})"]

    def block(
        title: str, rows: list[str] | None, head: str = "", tail: tuple[str, ...] = ()
    ) -> None:
        rows = None if rows is None else [" ".join(r.split()) for r in rows]
        if rows is None:
            out.append(f"{title}: unreadable")
            return
        out.append(f"{title}: {head or len(rows)}" if (head or rows) else f"{title}: none")
        out.extend(f"  {r}" for r in rows[:cap_each])
        if len(rows) > cap_each:
            out.append(f"  +{len(rows) - cap_each} more")
        out.extend(f"  {r}" for r in tail)  # a cut that must stay visible

    lane_block(data["lanes"], block)
    out.append(
        f"Main: {' '.join(str(data['main']).split())}"
        if data["main"] is not None
        else "Main: unreadable"
    )
    for title, rows in _row_parts(data):
        block(title, rows)
    run = data["running"]
    block(
        "Running items",
        None if run is None else [_gate_line(r) for r in run if not r.get("skipped")],
        None if run is None else str(sum(r.get("count", 1) for r in run)),
        tuple(_gate_line(r) for r in run or () if r.get("skipped")),
    )
    bad = data["unreadable"]
    out.append(
        "Could not read: "
        + " ".join("; ".join(f"{b['part']} ({b['reason']})" for b in bad).split())
        if bad
        else "Could not read: nothing"
    )
    return out
