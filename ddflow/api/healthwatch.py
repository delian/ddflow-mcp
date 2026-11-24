"""`ddflow health`: the watchdog's view, and its periodic pass (DX-health-watch).

``health()`` inspects every lane and reports; ``health(run=True)`` is the pass a scheduler,
loop or hook invokes: it also makes the corrections `[health].mode` allows and records the
run for `ddflow cadence`. Corrections never kill a process or delete work
(`services.healthwatch`).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services import healthwatch as HW
from ..services import restart_settle as RS
from ._base import _load
from .reporting.waitcycles import progress_of, wait_cycles


def findings_for(log, st, cfg, repo: Path, now: float | None = None, activity=None, alive=None):
    """(findings, cycles) as of ``now`` -- what `doctor` and `status` read."""
    at = time.time() if now is None else now
    cycles = wait_cycles(st, cfg, at, progress_of(log, st, cfg, at, activity=activity))
    return HW.inspect(log, st, cfg, repo, at, cycles, activity=activity, alive=alive), cycles


def render(mode: str, findings: list[Any], moves: list[dict[str, Any]]) -> str:
    if not findings:
        return f"All lanes healthy (mode {mode})."
    lines = [f"{len(findings)} finding(s) (mode {mode}):"]
    lines += [f"  {f.render()}" for f in findings]
    lines += [f"  -> {m['line']}" for m in moves]
    return "\n".join(lines)


def health(
    repo: Path,
    *,
    run: bool = False,
    mode: str = "",
    agent: str = "",
    now: float | None = None,
    activity=None,
    alive=None,
) -> O.Outcome:
    """Inspect; with ``run`` also correct per ``mode`` (default `[health].mode`) and record it."""
    log, cfg, st = _load(repo, agent)
    by_kind = HW.modes(cfg, mode)
    bad = sorted({m for m in by_kind.values() if m not in HW.MODES})
    if bad:
        return O.failed("health", f"unknown mode {bad[0]!r}: one of {', '.join(HW.MODES)}")
    mode = mode or cfg.health.mode
    active = HW.enabled(by_kind)
    at = time.time() if now is None else now
    settled = RS.settle(repo, log, cfg, now=at) if run else []
    if settled:
        log, cfg, st = _load(repo, agent)  # the lanes it ended changed the log
    found, cycles = findings_for(log, st, cfg, repo, at, activity, alive)
    moves: list[dict[str, Any]] = []
    if run and active:
        moves = HW.correct(log, st, cfg, found, cycles, by_kind, at, activity=activity)
        HW.record_run(log, mode, len(found), moves)
    return O.ok(
        "health",
        mode=mode,
        modes=by_kind,
        ran=run and active,
        findings=[f.as_dict() for f in found],
        moves=moves,
        settled=settled,
        count=len(found),
        text=render(mode, found, moves),
    )
