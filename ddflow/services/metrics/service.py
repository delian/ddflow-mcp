"""One entry point for every metrics view: ``run`` returns what to say and how it went."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ...adapters.registry import Registry
from ...config import Config
from ...core import clock
from ...core import progress as PR
from ...core.complexity import configured_model
from ...core.events import Event
from ...core.metrics import VIEWS
from ...core.model import State
from ..perf import suitewaste as SW
from .batch import build as batch_build
from .batch import has_figures as batch_ok
from .batch import text as batch_text
from .contention import build as contention_build
from .contention import has_figures as contention_ok
from .contention import text as contention_text
from .estimate import build as estimate_build
from .estimate import has_figures as estimate_ok
from .estimate import text as estimate_text
from .facts import collect, collect_spans
from .forecast import forecast as forecast_view
from .grid import sample as grid_sample
from .grid import utilisation
from .killed_runs import build as killed_build
from .killed_runs import has_figures as killed_ok
from .killed_runs import text as killed_text
from .lockgit import Probes
from .locks import build as locks_build
from .locks import has_figures as locks_ok
from .locks import text as locks_text
from .path_variants import build as variants_build
from .path_variants import has_figures as variants_ok
from .path_variants import text as variants_text
from .paths import build as paths_build
from .paths import has_figures as paths_ok
from .paths import text as paths_text
from .providers import Context, register
from .queue import build as queue_build
from .queue import cut as queue_cut
from .queue import text as queue_text
from .render import forecast as text_forecast
from .render import lanes as text_lanes
from .render import retro as text_retro
from .render import skips as text_skips
from .render import summary as text_summary
from .retro import timeline
from .runs_to_merge import provider as runs_provider
from .skips import audit
from .slo import assess as slo_assess
from .slo import ok as slo_ok
from .slo import text as slo_text
from .stages import build as stages_build
from .stages import has_figures as stages_ok
from .stages import text as stages_text
from .summary import build, has_figures
from .tiny import build as tiny_build
from .tiny import has_figures as tiny_ok
from .tiny import text as tiny_text

#: `swarm_metrics` and the swarm ledger import this package, so these resolve when first used.
SWARM: Registry[Callable[..., Any]] = Registry("swarm metrics")
SWARM.lazy("view", "ddflow.services.swarm_metrics:view")
SWARM.lazy("rows", "ddflow.services.swarm_metrics:provider")


def _swarm_rows(ctx: Context) -> Any:
    return SWARM["rows"](ctx)


register("swarm", _swarm_rows)
register("runs", runs_provider)


@dataclass
class Answer:
    ok: bool  # figures were computed
    reason: str = ""  # when not ok: what is missing (exit 2) or wrong (failed=True)
    failed: bool = False
    metrics: dict = field(default_factory=dict)
    text: str = ""


def parse_since(text: str, now: float) -> float | None:
    """``--since`` as epoch seconds: a duration back from ``now`` (7d, 12h) or a date."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return now - clock.parse_duration(text)
    except ValueError:
        pass
    try:
        day = clock.parse_date(text)
    except ValueError:
        raise ValueError(
            f"--since {text!r}: use a duration such as 7d or 12h, or a date YYYY-MM-DD"
        ) from None
    return clock.epoch(f"{day.isoformat()}T00:00:00Z") if isinstance(day, date) else None


def _stages(ctx: Context, group_by: str) -> Answer:
    return _figure(ctx, lambda c: stages_build(c, group_by), stages_ok, stages_text, "stage")


def _figure(ctx: Context, build, ok_of, text_of, subject: str) -> Answer:
    """The shared figure a derived view answers: build once (a ``ValueError`` is a bad
    call, not a figure), one min-sample gate, one text. Every derived view routes through
    here so the repeated body is not a duplicate-code cluster."""
    try:
        data = build(ctx)
    except ValueError as exc:
        return Answer(False, str(exc), failed=True)
    ok = ok_of(data)
    why = f"not enough data: fewer than {ctx.cfg.metrics.min_samples} samples behind any {subject}"
    return Answer(ok, "" if ok else why, metrics=data, text=text_of(data))


#: The views that are one figure, with their (build, has-figures, text, subject).
_VIEW_OF_FIGURE: dict[str, tuple] = {
    "slo": (slo_assess, slo_ok, slo_text, "service-level indicator"),
    "batch": (batch_build, batch_ok, batch_text, "size bucket"),
}


def _own_fold(
    view: str, events, state, cfg: Config, now: float, phase: str, floor, probes
) -> Answer:
    """The views that fold the log themselves: ``swarm`` (the baseline a fleet must beat),
    ``killed`` (runs cut off by a signal) and ``suitewaste`` (whole-suite runs by reason; it
    reads trees through ``probes``)."""
    if view == "swarm":
        return SWARM["view"](events, state, cfg, now, phase, floor)
    if view == "killed":  # the kill facts live in gate evidence, not in the shared facts
        data = killed_build(events, cfg, now, floor)
        ok = killed_ok(data)
        return Answer(
            ok, "" if ok else "no killed run in the window", metrics=data, text=killed_text(data)
        )
    if view == "contention":  # refusals live in lease.waiting, not in the shared facts
        data = contention_build(events, cfg, now, floor)
        ok = contention_ok(data)
        return Answer(
            ok,
            "" if ok else "no claim or commit refused on a contended glob in the window",
            metrics=data,
            text=contention_text(data),
        )
    if view == "estimate":
        if probes is None:
            return Answer(False, "estimate needs a git probe to measure actual landings")
        data = estimate_build(
            events,
            state,
            now,
            phase,
            floor,
            probes,
            cfg.metrics.min_samples,
            model=configured_model(cfg.metrics.estimate_model),
        )
        ok = estimate_ok(data)
        return Answer(
            ok,
            "" if ok else "not enough measurable landings outside the calibration window",
            metrics=data,
            text=estimate_text(data),
        )
    if probes is None:
        return Answer(False, "suitewaste needs a git probe to compare trees", failed=True)
    scope = (lambda item: PR.phase_of(state, item) == phase) if phase else None
    data = SW.build(events, cfg, now, probes, since=floor, in_scope=scope)
    ok = SW.has_figures(data)
    why = "" if ok else data["unavailable"].get("avoidable_share", "no whole-suite run in the log")
    return Answer(ok, why, metrics=data, text=SW.text(data))


def _locks(ctx: Context, probes: Probes | None) -> Answer:
    return _figure(ctx, lambda c: locks_build(c, probes), locks_ok, locks_text, "lock figure")


def _tiny(ctx: Context) -> Answer:
    return _figure(ctx, tiny_build, tiny_ok, tiny_text, "figure")


def _paths(ctx: Context) -> Answer:
    return _figure(ctx, paths_build, paths_ok, paths_text, "figure")


def _variants(ctx: Context, match: str = "") -> Answer:
    return _figure(ctx, lambda c: variants_build(c, match), variants_ok, variants_text, "figure")


def _retro(item: str, events: Sequence[Event], facts: Any, state: State) -> Answer:
    """The ``retro`` view: one item's timeline, refused without an id or a known item."""
    if not item:
        return Answer(False, "retro needs an item id", failed=True)
    if item not in state.items:
        return Answer(False, f"no item {item!r}", failed=True)
    t = timeline(events, facts, item)
    reason = "" if t["biggest_gap"] else f"{item} has fewer than two events to compare"
    return Answer(not reason, reason, metrics=t, text=text_retro(t))


def _lanes(events: Sequence[Event], cfg: Config, now: float, floor: float | None) -> Answer:
    """The ``lanes`` view: a grid sample over who worked in the window, with utilisation."""
    g = grid_sample(events, cfg, now, floor)
    u = utilisation(g["rows"])
    reason = "" if u["utilisation"] is not None else "no lane worked in the sampled window"
    return Answer(not reason, reason, metrics={**g, **u}, text=text_lanes(g, u))


def _queue(
    state: State, cfg: Config, inputs: Mapping[str, Any] | None, phase: str, full: bool
) -> Answer:
    """The ``queue`` view: always an answer (zero is a count here, not a missing sample)."""
    if inputs is None:
        return Answer(
            False, "queue needs the plan and the changes (the API builds them)", failed=True
        )
    if phase and (state.items[phase].kind != "phase" or state.items[phase].removed):
        return Answer(False, f"{phase!r} is not a phase", failed=True)
    data = queue_build(state, cfg, inputs, phase)
    text = queue_text(data, cfg, full)  # from the uncut figures: its limit is [delta].rows
    queue_cut(data, cfg, full)
    return Answer(True, metrics=data, text=text)


def run(  # noqa: C901, PLR0911, PLR0913 -- one view dispatch and its optional selectors
    events: Sequence[Event],
    state: State,
    cfg: Config,
    now: float,
    *,
    view: str = "summary",
    item: str = "",
    phase: str = "",
    since: str = "",
    group_by: str = "",
    match: str = "",
    probes: Probes | None = None,
    queue: Mapping[str, Any] | None = None,
    full: bool = False,
) -> Answer:
    """``now`` is an argument, not a read of the clock: a test freezes it."""
    if view not in VIEWS:
        return Answer(False, f"unknown view {view!r}: one of {', '.join(VIEWS)}", failed=True)
    try:
        floor = parse_since(since, now)
    except ValueError as exc:
        return Answer(False, str(exc), failed=True)
    if phase and phase not in state.items:
        return Answer(False, f"no phase {phase!r}", failed=True)
    if view == "queue":
        return _queue(state, cfg, queue, phase, full)
    if view in ("swarm", "suitewaste", "killed", "contention", "estimate"):
        return _own_fold(view, events, state, cfg, now, phase, floor, probes)
    if view == "forecast":
        f = forecast_view(collect_spans(events, state, now, cfg), state, cfg, now, phase)
        return Answer(f["available"], f["reason"], metrics=f, text=text_forecast(f))
    facts = collect(events, state, now, cfg)
    ctx = Context(facts, cfg, now, floor, phase)
    if view == "retro":
        return _retro(item, events, facts, state)
    if view == "stages":
        return _stages(ctx, group_by)
    if view == "locks":
        return _locks(ctx, probes)
    if view == "tiny":
        return _tiny(ctx)
    if view == "paths":
        return _paths(ctx)
    if view == "variants":
        return _variants(ctx, match)
    if view == "skips":
        a = audit(ctx)
        return Answer(True, metrics=a, text=text_skips(a))
    if view == "lanes":
        return _lanes(events, cfg, now, floor)
    if view in _VIEW_OF_FIGURE:
        return _figure(ctx, *_VIEW_OF_FIGURE[view])
    try:
        data = build(ctx, group_by or "gate")
    except ValueError as exc:
        return Answer(False, str(exc), failed=True)
    ok = has_figures(data)
    reason = (
        ""
        if ok
        else f"not enough data: fewer than {cfg.metrics.min_samples} samples behind any figure"
    )
    return Answer(ok, reason, metrics=data, text=text_summary(data))
