"""Recording a run of a defined job (`ddflow cadence --ran <job>`) with its run key, and the
one-shot's self-disable (SJ-time-spec).

A run is a `cadence.ran` event under the job's id, as the built-in passes always were. What this adds:
the evidence carries the RUN KEY of the occurrence the run answered (so that occurrence is done, however
the clock moves), and a one-shot (`at` / `in` only) that has run is switched off (`enabled = false`; its
runs stay in the log). A job defined by a file or `[cadence]` cannot be rewritten by an event without
replacing its whole definition, so it is not touched: the evaluator reports a one-shot that ran `done`
and never due again either way.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..core.model import Schedule
from ..services import jobdue as JD
from ..services import schedule as SV
from ..services import schedule_spec as SP
from ._base import _load

ONE_SHOT_FORMS = ("at", "in")


def is_one_shot(job: Schedule) -> bool:
    """Time triggers `at` / `in` only, and no cadence: a job that fires once."""
    forms = [form for form, _text in SP.triggers_of(job)]
    return bool(forms) and not job.cadence and all(f in ONE_SHOT_FORMS for f in forms)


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
    disabled = False
    if is_one_shot(d.job) and d.source == SV.SOURCE_LOG and d.job.enabled:
        log.append("schedule.updated", jid, {"enabled": False})
        disabled = True
    return O.ok("cadence.ran", cadence=jid, run_key=key, disabled=disabled, due=[])
