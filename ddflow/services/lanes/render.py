"""Plain-text output of the ledger and the advice: a table a terminal and a model both read."""

from __future__ import annotations

from collections.abc import Sequence

import ddflow.services.lanes.states as S

from ...core.clock import fmt_age
from .advise import Move
from .ledger import Lane
from .safe import safe

#: Seconds: below an hour a span reads in minutes, below two days in hours.
HOUR_S, TWO_DAYS_S = 3600, 172800


def _span(seconds: float) -> str:
    if seconds < HOUR_S:
        return fmt_age(seconds, "m")
    if seconds < TWO_DAYS_S:
        return fmt_age(seconds, "h")
    return fmt_age(seconds, "days")


def _state(ln: Lane) -> str:
    """The state; a stopped lane whose run left a `lane.ended` record names its class, not
    "reason unknown"."""
    if ln.also_working and ln.state in (*S.ACTIVE, *S.FREE):
        return "partly waiting"
    if ln.blocked:
        # a stopped lane keeps saying it stopped (it needs a resume), and that it waits
        if ln.state in (*S.ACTIVE, *S.FREE):
            return "waiting"
        return f"{_stopped_state(ln)}; waiting"
    return _stopped_state(ln)


def _stopped_state(ln: Lane) -> str:
    if ln.end_class and ln.state == S.STOPPED_UNKNOWN:
        return f"stopped ({ln.end_class})"
    if ln.end_class and ln.state == S.STOPPED_ENDED:
        return f"stopped ({ln.end_class}, item unfinished)"
    if ln.exit_report and ln.state == S.STOPPED_UNKNOWN:
        return (
            "stopped (exit reported)"
            if ln.exit_report.startswith("exit report: ")
            else "stopped (exit derived)"
        )
    return ln.state


def _step_text(ln: Lane) -> str:
    step = safe(ln.step) or "-"
    if ln.run_s:
        return f"{step} (running {_span(ln.run_s)})"
    return f"{step} (no live run)" if ln.run_lost else step


def _row(ln: Lane, now: float) -> tuple[str, ...]:
    beat = _span(now - ln.heartbeat) + " ago" if ln.heartbeat else "-"
    work = _span(now - ln.last_work) + " ago" if ln.last_work else "-"
    held = _span(now - ln.since) if ln.since else "-"
    return (
        safe(ln.name),
        safe(ln.harness) or "-",
        safe(ln.model) or "-",
        safe(ln.item) or "-",
        _step_text(ln),
        work,
        beat,
        _state(ln),
        held,
    )


def _foreign_line(ln: Lane) -> list[str]:
    """The lane's foreign ids on one line (CP-foreign-ids), or nothing. Each label is already safe
    (tokens and a `safe` value), so the join is not cut at the one-value cap."""
    if not ln.foreign_ids:
        return []
    return [f"  {safe(ln.name)}: foreign {', '.join(f.label() for f in ln.foreign_ids)}"]


def _waiting_notes(lanes: Sequence[Lane]) -> list[str]:
    """Under the table: why a lane waits, and which only heartbeats."""
    return [f"  {safe(ln.name)}: {safe(ln.blocked)}" for ln in lanes if ln.blocked] + [
        f"  {safe(ln.name)}: {safe(ln.quiet)}" for ln in lanes if ln.quiet
    ]


def _waker_line(ln: Lane) -> list[str]:
    """What the lane waits for with nothing to wake it (`wakers.flag`), or nothing."""
    if not ln.no_waker:
        return []
    if ln.waker_unknown:
        return [f"  {safe(ln.name)}: cannot tell what wakes it: {ln.no_waker}"]
    if not ln.resume_step:  # how its run ended decides what to do: the remedy above says it
        return [f"  {safe(ln.name)}: {ln.no_waker}"]
    return [f"  {safe(ln.name)}: needs resume: {ln.no_waker}: {ln.resume_step}"]


def render_ledger(lanes: Sequence[Lane], now: float, footer: str = "") -> str:
    """One line per lane: name, harness, model, item, step, last heartbeat, state, how long.

    ``footer`` (from `roster.select_roster`) says which lanes the table leaves out; it ends the
    text, also when no lane is left to list."""
    head = ("LANE", "HARNESS", "MODEL", "ITEM", "STEP", "WORK", "HEARTBEAT", "STATE", "FOR")
    rows = [head, *(_row(ln, now) for ln in lanes)]
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows]
    lines += _waiting_notes(lanes)
    for ln in lanes:
        if ln.state in S.STOPPED:
            if ln.remedy:
                lines.append(f"  {safe(ln.name)}: {safe(ln.remedy)}")
            elif ln.detail:
                lines.append(f"  {safe(ln.name)}: {safe(ln.detail)}")
            if ln.exit_report:
                lines.append(f"  {safe(ln.name)}: {ln.exit_report}")
        elif ln.detail and ln.state != "working":
            lines.append(f"  {safe(ln.name)}: {safe(ln.detail)}")
        if ln.claim:
            lines.append(f"  {safe(ln.name)}: {safe(ln.claim)}")
        lines += [f"  {safe(ln.name)}: {safe(w)}" for w in ln.waits]
        lines += _waker_line(ln)
        lines += _foreign_line(ln)
    text = "\n".join(lines) if lanes else "no lanes active in the window"
    return f"{text}\n{footer}" if footer else text


def render_advice(moves: Sequence[Move]) -> str:
    if not moves:
        return "nothing to do: no lane needs a move"
    out = []
    for i, m in enumerate(moves, 1):
        out.append(f"{i}. [{m.kind}] {m.text}")
        if m.command:
            out.append(f"   run: {m.command}")
    return "\n".join(out)


def render_ended(rows: Sequence[dict]) -> str:
    """One line per run end record (newest first): lane, item, class, exit, limit, cost."""
    if not rows:
        return "no lane run has ended on record"
    head = ("LANE", "ITEM", "CLASS", "EXIT", "LIMIT", "TOKENS", "COST_USD")
    body = [
        (
            safe(r["lane"]),
            safe(r["item"]) or "-",
            safe(r["class"]),
            "-"
            if r["exit_code"] is None
            else safe(f"{r['exit_code']} {r['exit_meaning']}".strip()),
            safe(f"{r['limit']} {r['reset']}".strip()) or "-",
            "n/a" if not r["tokens"] else safe(r["tokens"].get("total", "n/a")),
            "n/a" if r["cost_usd"] is None else f"{r['cost_usd']:.4f}",
        )
        for r in rows
    ]
    table = [head, *body]
    widths = [max(len(r[i]) for r in table) for i in range(len(head))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in table
    )
