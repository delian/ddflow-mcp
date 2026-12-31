"""`ddflow digest --away`: the report after an away window (AWY-digest).

Six parts from `services/away/digest`, the operator queue and the section builders of `ddflow delta`; no
second digest. Each part is read on its own: one that fails says so and costs the reader no other, and
never reads as "nothing happened". Read-only: showing it marks nothing as seen."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...core import clock
from ...core import outcome as O
from ...services.approvals._harness_scan import one_read
from ...services.away import digest as AD
from ...services.away import window as AW
from ...services.digest import queue as DQ
from ...services.digest.entry import Facts
from .delta import _SOURCE_ERRORS, _OneRead, _parse_since, _section
from .delta_sections import DeltaContext

KIND = "digest"
EMPTY, READ, UNREADABLE = "empty", "read", "unreadable"
#: part id -> (title, what it says when there is nothing).
TITLES = {
    "summary": ("summary", "nothing"),
    "shipped": ("shipped", "nothing was completed or merged"),
    "needs": ("needs you", "nothing waits for you"),
    "decided": ("decided for you", "nothing was decided without you"),
    "health": ("health, now", "nothing to report"),
    "not_done": ("not done, and why", "everything that was worked on is finished"),
}
HEALTH = ("main", "lanes", "jobs")
#: The parts that are one list, and what shows the rest of it.
LISTS = {
    "shipped": "`ddflow digest --away --json`",
    "needs": "`ddflow digest --queue` has each in full",
    "not_done": "`ddflow digest --away --json`",
}


def _needs(ctx: DeltaContext, period: AD.Period) -> AD.Part:
    queue = DQ.build(ctx.st, ctx.cfg, ctx.now, Facts(main=ctx.main_state))
    mine = sorted(queue.for_operator(), key=lambda e: e.since_s < period.start)  # new ones first
    rows = [{**e.as_dict(), "new": e.since_s >= period.start} for e in mine]
    lines = [
        f"{'NEW ' if r['new'] else ''}[{r['severity'].upper()}] {r['id']}  {AD.short(r['what'])}"
        f"  default: {AD.short(r['default']) or 'none'}  `{r['command']}`"
        for r in rows
    ]
    return AD.Part(lines, {"entries": rows, "new": sum(r["new"] for r in rows)})


def _health_now(ctx: DeltaContext) -> AD.Part:
    lines, data = [], {}
    for ident in HEALTH:
        got = _section(ident, ctx)
        data[ident] = {k: got[k] for k in ("status", "reason", "data")}
        if got["reason"]:
            lines.append(f"{got['title']}: could not be read: {got['reason']}")
            continue
        head, *detail = got["lines"]
        lines += [f"{got['title']}: {head}", *(f"  {d}" for d in detail[: ctx.cfg.delta.rows])]
    return AD.Part(lines, data)


def _summary(ctx: DeltaContext, period: AD.Period, parts: dict[str, AD.Part]) -> AD.Part:
    def of(part: str, key: str) -> Any:
        return parts[part].data.get(key) if part in parts else None

    def count(value: Any) -> str:
        return (
            "?" if value is None else str(len(value) if isinstance(value, (list, dict)) else value)
        )

    w, lines, rules = period.window, [], {}
    if w is not None:
        used = [r["answered_by"].removeprefix("policy:") for r in AW.uses(ctx.st, w)
                if period.holds(r["answered_at"])]  # fmt: skip
        rules = {
            r: {"used": used.count(r), "cap": cap} for r, cap in sorted(w.plan["rules"].items())
        }
        said = "; ".join(
            f"{r} {n['used']} (at most {n['cap']} for the same item and target)"
            for r, n in rules.items()
        )
        lines.append(f"automatic approvals by rule: {said}")
        lines.append(
            "cost and protected files were not limited by the window (AWY-budget, AWY-pool)"
        )
    lines.append(
        f"{count(of('shipped', 'items'))} shipped ({count(of('shipped', 'with_a_check_not_proven'))} with a "
        f"check not proven), {count(of('needs', 'entries'))} wait for you "
        f"({count(of('needs', 'new'))} new), {count(of('decided', 'rows'))} decided without you, "
        f"{count(of('not_done', 'items'))} not done with {count(of('not_done', 'checks_not_proven'))} "
        "check(s) not proven"
    )
    return AD.Part(lines, {"rules": rules})


def _read(ident: str, build: Callable[[], AD.Part], parts: dict[str, AD.Part]) -> dict[str, Any]:
    title, nothing = TITLES[ident]
    try:
        part = build()
    except _SOURCE_ERRORS as exc:
        why = f"{type(exc).__name__}: {exc}"
        lines = [f"could not be read: {why}"]
        return {
            "id": ident,
            "title": title,
            "status": UNREADABLE,
            "reason": why,
            "lines": lines,
            "data": {},
        }
    parts[ident] = part
    status = READ if part.lines else EMPTY
    return {"id": ident, "title": title, "status": status, "reason": "",
            "lines": part.lines or [nothing], "data": part.data}  # fmt: skip


def _laid_out(period: AD.Period, read: list[dict[str, Any]], most: int) -> str:
    """The parts one below the other, a long list cut at ``most`` lines (the data has all of it)."""
    text = [_heading(period)]
    for p in read:
        cut = p["lines"][:most] if p["id"] in LISTS else p["lines"]
        text += ["", f"## {p['title']}", *cut]
        if len(p["lines"]) > len(cut):
            text.append(f"+{len(p['lines']) - len(cut)} more ({LISTS[p['id']]})")
    text += ["", f"not shown yet: {'; '.join(AD.NOT_SHOWN)}"]
    return "\n".join(text) + "\n"


def _heading(period: AD.Period) -> str:
    if (w := period.window) is None:
        start, end = (clock.fmt_minute(clock.iso_at(t)) for t in (period.start, period.end))
        return f"# away report: {start} to {end} UTC (no away window: the time you asked for)"
    start, end = (AW.shown_at(w.plan, t) for t in (period.start, period.end))
    return f"# away report: {start} to {end}, {period.over}"


@one_read()  # each answer is proved against the transcripts: read them once
def _report(
    repo: Path, log, cfg, st, now: float, *, since: str = "", agent: str = ""
) -> dict[str, Any] | None:
    """The report as data with its `text`, on the last away window, or on the time ``since``. None when
    no window was in force and no ``since`` is given. ``ValueError`` for a ``since`` that is none."""
    period = (
        AD.Period(_parse_since(since, now), now, going_on=True)
        if since
        else AD.last_period(st, cfg, now)
    )
    if period is None:
        return None
    ctx = DeltaContext(
        repo=repo, log=_OneRead(log), cfg=cfg, st=st, now=now, since=period.start, agent=agent
    )
    parts: dict[str, AD.Part] = {}
    builders: dict[str, Callable[[], AD.Part]] = {
        "shipped": lambda: AD.shipped(ctx.events, st, cfg, period),
        "needs": lambda: _needs(ctx, period),
        "decided": lambda: AD.decided(ctx.events, st, cfg, period, rows=max(cfg.delta.rows, 1)),
        "health": lambda: _health_now(ctx),
        "not_done": lambda: AD.not_done(ctx.events, st, cfg, period, now),
    }
    read = [_read(ident, build, parts) for ident, build in builders.items()]
    read.insert(0, _read("summary", lambda: _summary(ctx, period, parts), parts))
    w = period.window
    return {
        "start": clock.iso_at(period.start, timespec="seconds"),
        "end": clock.iso_at(period.end, timespec="seconds"),
        "over": period.over,
        "window": w.ask if w else "",
        "parts": read,
        "unreadable": [p["id"] for p in read if p["status"] == UNREADABLE],
        "not_shown": list(AD.NOT_SHOWN),
        "text": _laid_out(period, read, max(cfg.delta.data_rows, 1)),
    }


def _away(repo: Path, log, cfg, st, now: float, *, since: str, agent: str) -> O.Outcome:
    data = _report(repo, log, cfg, st, now, since=since, agent=agent)
    if data is not None:
        return O.ok(KIND, **data)
    said = (
        "no away window was in force yet: `--since 8h` reports on any time (`ddflow away status`)"
    )
    return O.nothing(KIND, said, text=said)
