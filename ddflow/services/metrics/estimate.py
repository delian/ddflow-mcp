"""Compare planning estimates to completed landings outside the calibration window."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from typing import Protocol

from ...core import clock, complexity, progress
from ...core.events import Event
from ...core.model import Item, State

_KINDS = {"task.added", "worktree.merged", "item.completed"}
_SOURCES = ("calibrated", "filer")


class LandingProbe(Protocol):
    def landed_lines(self, before: str, after: str) -> int | None:
        """Measured changed text lines, or None if a landing cannot be measured."""


def _filed(event: Event) -> Item:
    row = event.data
    return Item(
        event.subject,
        row.get("kind") or "task",
        title=row.get("title") or "",
        body=row.get("body") or "",
        needs=list(row.get("needs") or []),
        globs=list(row.get("globs") or []),
        fixes=list(row.get("fixes") or []),
        estimate_lines=row.get("estimate_lines"),
    )


def _history(events: Sequence[Event], now: float) -> tuple[dict, dict, dict]:
    filed: dict[str, tuple[float, Event]] = {}
    landed: dict[str, tuple[float, Event]] = {}
    completed: dict[str, float] = {}
    chronicle = sorted(
        (
            (clock.epoch(event.ts, default=float("inf")), event)
            for event in events
            if event.kind in _KINDS
        ),
        key=lambda pair: pair[0],
    )
    for at, event in chronicle:
        if at > now:
            break
        if event.kind == "task.added":
            # Refiling starts a new definition with its own landing and completion.
            filed[event.subject] = at, event
            landed.pop(event.subject, None)
            completed.pop(event.subject, None)
        elif event.kind == "worktree.merged":
            landed[event.subject] = at, event
        else:
            completed[event.subject] = at
    return filed, landed, completed


def _summarize(pairs: list[tuple[int, int]], minimum: int, model: complexity.Model) -> dict:
    figures = asdict(complexity.backtest(pairs, model))
    if figures["samples"] < minimum:
        figures.update(rank_correlation=None, within_one=None)
    if figures["small_samples"] < minimum:
        figures["small_over_400"] = None
    return figures


def build(
    events: Sequence[Event],
    state: State,
    now: float,
    phase: str,
    since: float | None,
    probes: LandingProbe,
    minimum: int,
    *,
    model: complexity.Model = complexity.DEFAULT_MODEL,
) -> dict:
    calibration_end = clock.epoch(f"{model.cutoff}T00:00:00Z")
    start = max(since or calibration_end, calibration_end)
    filed, landed, completed = _history(events, now)
    groups: dict[str, list[tuple[int, int]]] = {source: [] for source in _SOURCES}
    unmeasured = 0
    for item in sorted(filed.keys() & completed.keys()):
        created, draft = filed[item]
        if created < start or (phase and progress.phase_of(state, item) != phase):
            continue
        planned = complexity.estimate(_filed(draft), model=model)
        if planned is None:
            continue
        landing = landed.get(item)
        if landing is None or not created <= landing[0] <= completed[item]:
            unmeasured += 1
            continue
        data = landing[1].data
        lines = probes.landed_lines(
            str(data.get("landed_before") or ""), str(data.get("landed_after") or "")
        )
        if lines is None:
            unmeasured += 1
            continue
        groups[planned.source].append((planned.lines, lines))
    return {
        "calibration": model.cutoff,
        "unmeasured": unmeasured,
        **{source: _summarize(pairs, minimum, model) for source, pairs in groups.items()},
    }


def has_figures(data: dict) -> bool:
    return any(data[source]["within_one"] is not None for source in _SOURCES)


def _percentage(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def text(data: dict) -> str:
    rows = [f"Estimate backtest for tasks filed from {data['calibration']}"]
    for source in _SOURCES:
        row = data[source]
        rho = row["rank_correlation"]
        rows.append(
            f"  {source}: {row['samples']} pairs, rank correlation "
            f"{'n/a' if rho is None else f'{rho:.3f}'}, "
            f"{_percentage(row['within_one'])} within one size band, "
            f"{_percentage(row['small_over_400'])} of small estimates over 400 lines "
            f"({row['small_samples']} small estimates)"
        )
    if data["unmeasured"]:
        rows.append(f"  {data['unmeasured']} completed tasks without a measurable landing")
    return "\n".join(rows)
