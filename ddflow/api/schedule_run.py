"""Recording a run of a defined job (`ddflow cadence --ran <job>`) with its run key, and the
one-shot's self-disable (SJ-time-spec).

A run is a `cadence.ran` event under the job's id, as the built-in passes always were. What this adds:
the evidence carries the RUN KEY of the occurrence the run answered (so that occurrence is done, however
the clock moves), and a one-shot (`at` / `in` only) with no time left to run is switched off (`enabled =
false`; its runs stay in the log). A job defined by a file or `[cadence]` cannot be rewritten by an event
without
replacing its whole definition, so it is not touched: the evaluator judges each of its times by itself and
reports it `done` once every one was run (a run by hand answers none of them).
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import jobdue as JD
from ..services import schedule as SV
from ..services import schedule_spec as SP
from ._base import _load


def record_run(repo: Path, jid: str, *, note: str = "", agent: str = "") -> O.Outcome | None:
    """Record a run of the defined job ``jid``; None when no such job is defined (the caller then
    reports an unknown name)."""
    log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    d = defs.jobs.get(jid)
    if d is None:
        return None
    verdict = next((v for v in JD.evaluate(cfg, st, defs, CLOCK.wall()) if v.job == jid), None)
    key = verdict.run_key if verdict is not None and verdict.due else ""
    log.append("cadence.ran", jid, {"result": "", "evidence": {"note": note, "key": key}})
    _log, _cfg, st = _load(repo, agent)  # with the run just recorded
    finished = JD.is_finished(cfg, st, SV.definitions(repo, cfg, st), jid, CLOCK.wall())
    disabled = finished and SP.switch_off_if_one_shot(log, d)
    return O.ok("cadence.ran", cadence=jid, run_key=key, disabled=disabled, due=[])
