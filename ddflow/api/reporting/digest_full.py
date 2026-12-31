"""The sections `ddflow digest` adds below the queue (OD-digest): how far each phase is and when it may be
done, what is offered next, and what `ddflow delta` says happened since.

It measures nothing of its own: the phases are `services/digest/progress`, the estimate
`services/digest/eta`, the rest the section builders of `ddflow delta`. Read-only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core import clock
from ...services import progress_line as PL
from ...services.digest import eta as ETA
from ...services.digest import progress as DP
from ...services.digest.queue import Queue
from ...services.metrics.facts import collect_spans
from .delta import _OneRead, _parse_since, _render_delta, _section, _trim
from .delta_sections import DeltaContext


def _names(text: str) -> list[str]:
    return [n.strip() for n in text.split(",") if n.strip()]


def _phases(ctx: DeltaContext, queue: Queue) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """The phases with movement and their estimates: as data, as lines, and what was not shown."""
    cfg, st = ctx.cfg, ctx.st
    facts = collect_spans(ctx.events, st, ctx.now, cfg)
    window = clock.parse_duration(cfg.digest.eta_window)
    watch = _names(cfg.digest.watch)
    notes = [f"[digest].watch names no phase {p!r}" for p in watch if not DP.is_phase(st, p)]
    over = [p for p in watch if DP.is_phase(st, p) and not DP.is_open(st, p)]
    notes += [f"watched phase {p} is {st.items[p].state}" for p in over]
    touched = ETA.finished_since(facts, st, ctx.now - window)
    found = DP.moving(st, touched, watch)
    shown = found[: cfg.digest.phases]
    if len(found) > len(shown):
        notes.append(f"{len(found) - len(shown)} more moving phase(s) ([digest].phases)")
    contended = [b.item for b in ctx.plan.blocked if b.reason == "conflict"]
    data, lines = [], []
    for row in DP.rows(st, ctx.plan, shown):
        guess = ETA.estimate(
            facts,
            st,
            cfg,
            ctx.now,
            row.id,
            pending=queue.for_operator(),
            contended=contended,
        )
        data.append({**row.as_dict(), "eta": guess.as_dict()})
        lines += [DP.phase_line(row), f"    {ETA.line(guess)}"]
    return data, lines, notes


def _below(
    repo: Path, log, cfg, st, queue: Queue, *, since: str = "", agent: str = ""
) -> dict[str, Any]:
    """Everything below the queue, as data with its `text`. ``ValueError`` for a ``since`` that is none."""
    start = _parse_since(since or cfg.delta.since, queue.now)
    ctx = DeltaContext(
        repo=repo,
        log=_OneRead(log),
        cfg=cfg,
        st=st,
        now=queue.now,
        since=start,
        agent=agent,
    )
    phases, lines, notes = _phases(ctx, queue)
    after = DP.next_lines(ctx.plan, cfg.digest.next)
    built = [_section(ident, ctx) for ident in dict.fromkeys(_names(cfg.digest.sections))]
    stamp = clock.iso_at(start, timespec="seconds")
    text = ["", "## progress", PL.headline(st, cfg), *lines, *notes, *after, ""]
    if built:
        text.append(_render_delta(stamp, built, cfg.delta.rows, "ddflow delta --full", "##"))
    return {
        "since": stamp,
        "phases": phases,
        "next": [i.id for i in ctx.plan.ready[: cfg.digest.next]],
        "held": DP.held(ctx.plan),
        "sections": _trim(built, cfg.delta.rows, cfg.delta.data_rows),
        "phase_notes": notes,
        "text": "\n".join(text).rstrip("\n") + "\n",
    }
