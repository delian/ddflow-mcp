"""The supervisor of one detached spawned lane (XA-spawn-run): ``python -m ddflow.api.spawn_supervise
<repo> <lane>``, started by ``spawn --run`` through the jobs launcher (its own session, a log file).

It reads the lane's registry entry, starts the agent through ``lanes.launch`` (the one guard: template
approval, hooks, the endpoint slots it then HOLDS for the lane's lifetime), copies every canonical
event to the lane's bounded events file (what ``spawn status`` reads), feeds the same stream to the
runtime budget stop (``lanes.budgetstop.enforce``), stops the lane when it is sent SIGTERM (what ``spawn stop`` sends: the interrupt, then a stop after ``lanes.stop_grace_s``), and when the lane ends writes the ONE ``lane.ended`` event
(``Launched.end_record``), frees the slots and records the end in the registry.

No key value is read here beyond what ``lanes.launch`` hands the child by env NAME; nothing printed
or stored names one. Bounded: one pass, one warn, one interrupt, one end record.
"""

from __future__ import annotations

import copy
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import outcome as O
from ..core.schedule import dep_status
from ..services import modelreg
from ..services.approvals import question as Q
from ..services.lanes import budgetstop as BS  # noqa: F401  (tests patch it here)
from ..services.lanes import ended as EN
from ..services.lanes import jobwait as JW
from ..services.lanes import launch as LN
from ..services.lanes import launch_template as T
from ..services.lanes import registry as REG
from ..services.lanes import reoffer as RO
from ..services.swarm import score
from . import ask_wake, spawn_run
from ._base import _load, _load_fresh
from .lifecycle.heartbeat import release
from .model_cmds import LOCAL
from .spawn_startup import (  # noqa: F401  (the supervisor's names: its tests use them here)
    Tee,
    _Attempt,
    _dispose,
    _drain,
    _GuardWatch,
    _heard,
    _Lane,
    _self,
    cleanup_report,
)

ARGS = 2  #: <repo> <lane>


def _world(
    repo: Path, lane: str, st: Any, templates: dict[str, T.Template], cfg: Config
) -> score.World:
    """The other live spawned lanes and satisfied needs, so ``launch`` judges the real fleet and
    the scheduler's dependency verdicts (this lane itself is excluded: it is being started)."""
    live = []
    for e in REG.entries(repo):
        if e.lane == lane or not REG.live(e, CLOCK.wall()):
            continue
        item = st.items.get(e.item)
        fam = templates[e.template].family if e.template in templates else ""
        live.append(score.Live(e.item, tuple(item.globs) if item else (), fam))
    done = frozenset(n for it in st.items.values() for n in it.needs if dep_status(st, n, cfg)[0])
    return score.World(done=done, live=tuple(live))


def _fail(repo: Path, e: REG.Entry, log: Any, cfg: Any, signal_name: str, why: str) -> int:
    """The lane never ran: record it, free the item."""
    status = SimpleNamespace(state="failed", exit_code=None, exit_meaning="", limit="", detail=why)
    EN.record(
        log.append, cfg, lane=e.lane, item=e.item, status=status, harness="", model="", route=e.route,
        usage=EN.usage_of([], cfg.lanes.end_model_patterns), signals=(signal_name,),
    )  # fmt: skip
    REG.clear_stop(repo, e.lane)
    REG.update(repo, e.lane, state=REG.FAILED, detail=why, ended_at=CLOCK.wall())
    release(repo, e.item, note=f"spawn {e.lane} did not start: {why}", agent=e.holder or e.lane)
    sys.stderr.write(f"spawn: lane {e.lane} did not start: {why}\n")
    return O.FAIL


def _release_if_transient(repo: Path, e: Any, lane: str, data: dict | None) -> None:
    """A transient end (exit 75, a recorded restart) is not a failure: the claim is given back, so
    the item is ready again and the next lane does not wait for the lease to run out."""
    if (data or {}).get("class") != EN.TRANSIENT:
        return
    release(
        repo,
        e.item,
        note=f"spawn {lane} ended transient (exit {data.get('exit_code')})",
        agent=e.holder or lane,
    )


def _item_open(repo: Path, item: str, agent: str) -> bool:
    """The lane's item is a unit of work not done or abandoned, read from the log as it is NOW
    (the run changed it): an exit 0 over such an item is not a success. A state that cannot be
    read is unknown, not done, so it reads as open: the lane is then `unfinished` (check the
    item), never `ok` on no evidence. An item the log does not hold, or a phase, is not open."""
    if not item:
        return False
    try:
        it = _load_fresh(repo, agent)[2].items.get(item)
    except (OSError, ValueError):
        return True
    return it is not None and it.is_work and not it.terminal


def _unfinished_signal(repo: Path, item: str, agent: str) -> tuple[str, ...]:
    """``("unfinished",)`` when the lane's item is still open, so an exit 0 is not read as ok."""
    return (EN.UNFINISHED_SIGNAL,) if _item_open(repo, item, agent) else ()


def _questions(repo: Path, e: Any, lane: str) -> list[str]:
    """The lane's questions about its item that no person has answered yet."""
    _log, _cfg, st = _load(repo, "")
    return Q.waiting_on(st, e.holder or lane, getattr(e, "item", ""), CLOCK.wall())


def _reoffer(repo: Path, lane: str, e: Any, data: Any, events: Any, cap: int) -> None:
    """A lane that ended its turn asking the absent user to confirm is answered and resumed
    (the ``spawn resume`` route), at most ``cap`` times; any refusal leaves it `unfinished`.
    A lane whose question already waits for the operator is left parked: only they can answer."""
    if (data or {}).get("class") == EN.UNFINISHED and (asked := _questions(repo, e, lane)):
        REG.update(
            repo,
            lane,
            detail=f"unfinished: waits for the operator's answer to {', '.join(asked)}; once "
            f"answered: ddflow spawn resume {lane}",
        )
        return
    if not RO.should_reoffer(data, events, resumes=e.resumes, cap=cap):
        if (data or {}).get("class") == EN.UNFINISHED and RO.asks_confirmation(
            RO.last_text(events)
        ):
            REG.update(  # budget spent: the pending ask stays visible, never a silent limbo
                repo, lane,
                detail=f"unfinished: it asked for confirmation ({RO.excerpt(RO.last_text(events))!r}); {e.resumes} re-offer(s) did not settle it: answer it with spawn resume {lane} --task <answer>",
            )  # fmt: skip
        return
    wait_s = _load(repo, "")[1].agent.ask_wait_s
    got = spawn_run.resume(repo, lane, task=RO.answer(wait_s), agent=e.holder or lane)
    if getattr(got, "exit", None) != O.OK:  # a refused resume must not hide the pending ask
        why = (getattr(got, "reason", "") or "refused")[:200]
        REG.update(
            repo,
            lane,
            detail=f"unfinished: it asked for confirmation ({RO.excerpt(RO.last_text(events))!r}); the re-offer was refused ({why}): spawn resume {lane} --task <answer>",
        )


def _note(repo: Path, lane: str, base: Any, detail: str) -> bool:
    """Write the lane's detail only while the registry still holds the run ``base`` (one locked
    read-compare-write): a follow-up that outlived its run never labels the newer one."""
    try:
        with REG.locked(repo, lane):
            now = REG.read(repo, lane)
            if now is None or not JW.same_run(base, now):
                return False
            REG.update(repo, lane, detail=detail)
            return True
    except REG.LockTimeout:
        return (
            False  # the caller decides: a lost needs-resume note falls back to the re-offer route
        )


def _await_jobs(
    repo: Path, holder: str, item: str, cfg: Any, live: list[Any]
) -> tuple[list, float]:
    """Poll the holder's own live jobs every ``job_resume_poll_s`` for at most ``job_resume_wait_s``;
    the jobs still running at the bound and the seconds waited. Never stops a job."""
    waited, wait_s = 0.0, float(cfg.lanes.job_resume_wait_s)
    while waited < wait_s and live:
        step = min(float(cfg.lanes.job_resume_poll_s), wait_s - waited)
        CLOCK.sleep(step)
        waited += step
        live = JW.own_live_jobs(_load_fresh(repo, holder)[2].jobs, item, holder)
    return live, waited


def job_follow_up(repo: Path, lane: str, e: Any, cfg: Any, klass: str = "") -> bool:
    """A lane that ended with its item open while a detached job of its OWN still runs is resumed
    when that job ends, bounded by ``[lanes].job_resume_wait_s``; a job that outlives the bound
    (or a wait of 0) leaves the lane `needs-resume` naming the job. The job is never stopped.
    True when the lane had such a job (this follow-up handled it). Only ends of class
    ``[lanes].job_resume_ends`` qualify: every other class (an operator stop, a crash, a budget stop)
    is left to the existing re-offer route, which is its resumer.

    Ports and adapters: api layer (use-case orchestration); reuses the lane registry (REG), the
    job store via ``_load_fresh``, the CLOCK port and ``spawn_run.resume``; the ownership and
    wording rules are pure functions in ``services/lanes/jobwait.py``. No new port."""
    holder = e.holder or lane
    if klass not in cfg.lanes.job_resume_ends or not _item_open(repo, e.item, holder):
        return False
    base = REG.read(repo, lane)  # read BEFORE the job scan: it anchors this follow-up to its run
    if base is None or not JW.same_run(e, base):
        return False
    jobs_now = _load_fresh(repo, holder)[2].jobs
    live = JW.own_live_jobs(jobs_now, e.item, holder)
    early = JW.ended_since(jobs_now, e.item, holder, float(base.ended_at or 0))
    if not live and not early:
        return False
    wait_s = float(cfg.lanes.job_resume_wait_s)
    ids = ", ".join(j.id for j in [*early, *live])
    if wait_s > 0:
        _note(repo, lane, base, f"waiting up to {wait_s:.0f}s for its job {ids} to end")
    live, waited = _await_jobs(repo, holder, e.item, cfg, live)
    now = REG.read(repo, lane)
    if now is None or not JW.same_run(base, now):
        return True  # another run took the lane while it waited: this follow-up is stale
    if live:
        noted = _note(
            repo, lane, base,
            f"needs-resume: its job {', '.join(j.id for j in live)} still runs after "
            f"{waited:.0f}s (left running): once it ends, ddflow spawn resume {lane}",
        )  # fmt: skip
        return noted  # False (a busy lock): not handled, so the re-offer route runs
    jobs = [j for j in _load_fresh(repo, holder)[2].jobs.values() if j.id in ids.split(", ")]
    got = spawn_run.resume(repo, lane, task=JW.continuation(jobs), agent=holder)
    if getattr(got, "exit", None) != O.OK:
        why = (getattr(got, "reason", "") or "refused")[:200]
        _note(
            repo, lane, base,
            f"needs-resume: its job {ids} ended but the resume was refused ({why}): "
            f"ddflow spawn resume {lane}",
        )  # fmt: skip
    return True


def _follow_up(repo: Path, lane: str, e: Any, data: Any, events: Any, cfg: Any) -> None:
    """An ended lane is resumed for an ask answered while it ran that it never saw
    (RA-answered-wake), else when its own detached job ends (LN-headless-resume-on-job-end); else
    it is answered if it ended asking the absent user."""
    if ask_wake.after_end(repo, e) or job_follow_up(
        repo, lane, e, cfg, (data or {}).get("class", "")
    ):
        return
    _reoffer(repo, lane, e, data, events, cfg.continuation.max_reoffers)


def _hang_detail(lanes: _Lane, starts: int) -> str:
    kept = ", ".join(lanes.evidence) or "none could be written"
    return f"hung at startup in {starts} start(s) (lanes.run_start_retries); evidence: {kept}"


def _start_client(lanes: _Lane, req: LN.Request) -> tuple[Any, _Attempt, int, bool] | int:
    """Launch and watch the lane's client, again while it hung at startup with nothing observed, at
    most ``lanes.run_start_retries`` times more: (the last launch, its run, the starts, whether a
    stop was asked), or the exit code of a launch that was refused."""
    repo, e, cfg, log = lanes.repo, lanes.e, lanes.cfg, lanes.log
    starts = 0
    while True:  # bounded: at most 1 + lanes.run_start_retries starts
        r = LN.launch(req)
        if isinstance(r, LN.Refused):
            why = "; ".join(r.reasons)[:500]
            if starts:
                why = f"restart refused: {why}; {_hang_detail(lanes, starts)}"
                return _fail(repo, e, log, cfg, "startup_hang", why)
            return _fail(repo, e, log, cfg, "refused", why)
        starts += 1
        run = lanes.run(r)
        stop_asked = bool(lanes.asked) or REG.stop_requested(repo, e.lane)
        if not (run.hung and starts <= cfg.lanes.run_start_retries and not stop_asked):
            return r, run, starts, stop_asked
        note = f"lane.startup_retry {e.lane}: {_hang_detail(lanes, starts)}; starting it again"
        sys.stderr.write(f"spawn: {note}\n")
        log.append("session.note", e.item, {"text": note, "item": e.item, "source": LN.NOTE_SOURCE})
        REG.update(repo, e.lane, detail=f"hung at startup {starts} time(s): starting it again")
        _dispose(repo, e, lanes.t, r)
        if lanes.asked or REG.stop_requested(repo, e.lane):  # asked while it was cleared away
            why = f"stopped before a restart; {_hang_detail(lanes, starts)}"
            return _fail(repo, e, log, cfg, "operator_stopped", why)


def _failed_start(repo: Path, e: Any, lanes: _Lane, starts: int, left: str) -> int:
    """The client hung in every start: it did nothing, so the lane failed and its item is ready."""
    release(repo, e.item, note=f"spawn {e.lane} hung at startup", agent=e.holder or e.lane)
    REG.update(
        repo, e.lane, state=REG.FAILED, ended_at=CLOCK.wall(),
        detail=f"startup_hang: {_hang_detail(lanes, starts)}" + (f"; {left}" if left else ""),
    )  # fmt: skip
    return O.FAIL


def supervise(repo: Path, lane: str) -> int:
    repo = Path(repo)
    e = REG.read(repo, lane)
    if e is None:
        sys.stderr.write(f"spawn: no registry entry for lane {lane!r}\n")
        return O.FAIL
    log, cfg, st = _load(repo, e.holder or lane)
    templates, _ = T.load(repo / cfg.swarm.launch_templates_file, repo)
    t = templates.get(e.template)
    if t is None or t.digest() != e.digest:
        return _fail(
            repo, e, log, cfg, "refused", "the template changed since the run was admitted"
        )
    REG.update(repo, lane, **_self())
    lanes = _Lane(repo, e, t, cfg, log, asked=[], stop=[], evidence=[])
    signal.signal(signal.SIGTERM, lanes.sigterm)
    run_cfg = copy.deepcopy(cfg)
    run_cfg.swarm.launch_enabled = (
        True  # [spawn] enabled was judged by the verb; this is its launch
    )
    req = LN.Request(
        template=t, item=e.item, agent=e.holder or lane, repo=repo, worktree=Path(e.worktree),
        home=Path(e.home), state=st, cat=modelreg.load(local_dir=repo / LOCAL),
        world=_world(repo, lane, st, templates, cfg), cfg=run_cfg, log=log,
        session=e.session, resume_prompt=e.task,
    )  # fmt: skip
    started = _start_client(lanes, req)
    if isinstance(started, int):
        return started
    r, run, starts, stop_asked = started
    signals, tee, status = run.signals, run.tee, run.status
    failed_to_start = run.hung and not stop_asked
    detail = run.details[0] if run.details else ""
    if run.hung and stop_asked and "operator_stopped" not in signals:
        signals.append("operator_stopped")
    if failed_to_start:
        detail = f"{detail}; {_hang_detail(lanes, starts)}"
    end_failed = ""
    try:
        data = r.end_record(
            log.append,
            cfg,
            lane=lane,
            item=e.item,
            events=tee.seen,
            signals=tuple(
                dict.fromkeys([*signals, *_unfinished_signal(repo, e.item, e.holder or lane)])
            ),
            detail=detail,
        )
    except TimeoutError as exc:  # the log lock stayed busy through every retry (B9026090c5d)
        data, end_failed = None, f"end record not written: {exc}"[:300]
        sys.stderr.write(f"spawn: {end_failed}; `ddflow spawn stop {lane}` settles it\n")
    _release_if_transient(repo, e, lane, data)
    left = _dispose(repo, e, t, r)
    REG.clear_stop(repo, lane)
    if end_failed:  # stays unsettled on purpose: `spawn stop` settles it from the stream
        REG.update(repo, lane, detail=end_failed)
        return O.FAIL
    if failed_to_start:
        return _failed_start(repo, e, lanes, starts, left)
    REG.update(
        repo, lane, state=REG.ENDED, ended_at=CLOCK.wall(),
        detail=f"{(data or {}).get('class', status.state)}; {tee.dropped} event(s) not kept"
        + (f"; {left}" if left else ""),
    )  # fmt: skip
    _follow_up(repo, lane, e, data, tee.seen, cfg)
    return O.OK


def main(argv: list[str] | None = None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if len(a) != ARGS:
        sys.stderr.write("usage: python -m ddflow.api.spawn_supervise <repo> <lane>\n")
        return O.NOTHING
    return supervise(Path(a[0]), a[1])


if __name__ == "__main__":
    sys.exit(main())
