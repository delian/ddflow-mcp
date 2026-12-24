"""The deferred-covered completion class (D-deferred-full-suite-2026-12-01).

A required `ci`/`unit_tests` gate recorded `partial` and awaiting the scheduled whole-suite run
settles a completion while that run is scheduled: it is its own class on the completion record,
neither passed, nor a coverage gap, nor forced. Split out of `rules.py` (small-files ratchet).
"""

from __future__ import annotations

from typing import Any

from ...config import Config
from ...core.model import Item, State
from .. import gate_accept as GA
from ..gates import deferred_outcome as DO


def deferred_ci_settles(cfg: Config, it: Item, gate: str) -> bool:
    """A deferred `ci` partial (its whole suite left to the scheduled run) is settled while that
    run is still scheduled: with the deferral off nothing would ever settle it."""
    return (
        gate in ("ci", "unit_tests")
        and cfg.ci.full_suite_interval_s > 0
        and DO.awaits_deferred_run(it, gate)
    )


def deferred_covered(cfg: Config, it: Item, s, required, state: State | None) -> list[str]:
    """The required gates of the pipeline whose ONLY settlement is the scheduled whole-suite run
    (`deferred_ci_settles`): not passed, not an excused skip, not a person's acceptance."""
    return [
        g
        for g in s.pipeline
        if g in required
        and g not in s.not_applicable
        and deferred_ci_settles(cfg, it, g)
        and not it.gate_satisfied(g, True)
        and not (state is not None and GA.accepted(state, it, g, cfg).ok)
    ]


def no_landing(it: Item, covered: list[str]) -> str:
    """Why ``covered`` gates cannot be settled later ("" when they can): the scheduled run is
    requested, and rebuilt when lost, from the item's recorded landing. An item merged by hand has
    none, so nothing would ever run its suite (B3467436066)."""
    if not covered or it.merged_sha:
        return ""
    ways = {
        "ci": f"`ddflow gate run {it.id} ci --full`",
        "unit_tests": f"`ddflow gate run {it.id} unit_tests --force --reason <why>`",
    }
    return (
        f"gate(s) {', '.join(covered)} were left to the scheduled whole-suite run, but no landing of "
        f"{it.id} is on record, so no run would be requested: land it with `ddflow merge {it.id}`, or, "
        "when it was merged another way, run the suite in each of them: "
        + ", ".join(ways[g] for g in covered if g in ways)
    )


def deferred_fields(v: Any) -> dict[str, list[str]]:
    """The optional ``deferred_covered`` field every ``item.completed`` writer adds (one helper, so
    `complete` and the PR settlement cannot drift): its own class on the record, never `forced`."""
    return {"deferred_covered": list(v.deferred_covered)} if v.deferred_covered else {}
