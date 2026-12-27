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
import functools
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..adapters import proc as _proc
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core import outcome as O
from ..core.schedule import dep_status
from ..services import inbox as IB
from ..services import jobs as J
from ..services import modelreg
from ..services.approvals import question as Q
from ..services.lane_driver import Result
from ..services.lanes import budgetstop as BS
from ..services.lanes import ended as EN
from ..services.lanes import jobwait as JW
from ..services.lanes import launch as LN
from ..services.lanes import launch_template as T
from ..services.lanes import prepare as PR
from ..services.lanes import registry as REG
from ..services.lanes import reoffer as RO
from ..services.lanes import watchdog as WD
from ..services.swarm import lanehooks as LH
from ..services.swarm import lanehooks_guard as GD
from ..services.swarm import score
from . import ask_wake, spawn_run
from ._base import _load, _load_fresh
from .lane_backend import record_session
from .lifecycle.heartbeat import release
from .model_cmds import LOCAL

ARGS = 2  #: <repo> <lane>
#: How long after the stream ends the supervisor waits for the agent's own exit before stopping it.
EXIT_POLL_S = 0.1


class Tee:
    """The driver, with every event it yields copied to the lane's events file first. The budget
    stop and the supervisor read the SAME stream (``process-headless`` hands each event out once)."""

    def __init__(
        self, driver: Any, repo: Path, lane: str, max_bytes: int, on_event=None, on_session=None
    ) -> None:
        self._d, self._repo, self._lane, self._max = driver, repo, lane, max_bytes
        self._on_event = on_event  # called with every event: the watchdog's "not silent", the guard
        self._on_session = on_session  # called once with the agent's session id (CP-backend-iface)
        self._session = ""
        self.seen: list[Any] = []
        self.dropped = 0

    def events(self, h: Any, idle_s: float | None = None):
        for ev in self._d.events(h, idle_s):
            self.seen.append(ev)
            if self._on_event:
                self._on_event(ev)
            sid = ev.fields.get("session") if ev.event == "started" and ev.fields else None
            if self._on_session and isinstance(sid, str) and sid and sid != self._session:
                self._session = sid
                self._on_session(sid)
            row = {"seq": ev.seq, "event": ev.event, "fields": dict(ev.fields or {})}
            if not REG.append_event(self._repo, self._lane, row, max_bytes=self._max):
                self.dropped += 1
            yield ev

    def __getattr__(self, name: str) -> Any:
        return getattr(self._d, name)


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


def _self() -> dict[str, Any]:
    """This process as the registry's supervisor: its pid and kernel start time (the identity a
    ``spawn stop`` proves before it signals anything)."""
    pid = _proc.current_pid()
    return {"supervisor_pid": pid, "supervisor_start": J.proc_start(pid)}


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


def _stop_if_running(driver: Any, handle: Any, cfg: Any) -> None:
    """The escalation after an interrupt the agent ignored: the contract's stop."""
    if driver.status(handle).state in ("starting", "running"):
        driver.stop(handle, cfg.lanes.stop_grace_s)


def _wait_exit(driver: Any, handle: Any, grace_s: float) -> Any:
    """The status once the agent exited; stopped after ``grace_s`` if it will not."""
    waited = 0.0
    while waited < grace_s:
        st = driver.status(handle)
        if st.state not in ("starting", "running"):
            return st
        CLOCK.sleep(EXIT_POLL_S)
        waited += EXIT_POLL_S
    driver.stop(handle, grace_s)
    return driver.status(handle)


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


def _start_watchdog(
    wd: WD.Watchdog, stop: Any, done: threading.Event, busy: Any, evidence: Any
) -> None:
    """Start the silence and wall bounds' thread: when one fires the lane is stopped with the
    `idle_timeout` signal and the sentence goes to the end record (only if that stop WON)."""

    def fired(kind: str) -> None:
        bound = wd.wall_s if kind == "wall" else wd.idle_s
        stop(f"watchdog-{kind}", "idle_timeout", WD.detail(kind, bound) + evidence())

    if wd.idle_s or wd.wall_s:
        threading.Thread(
            target=WD.run,
            args=(wd, CLOCK.monotonic, fired, done),
            kwargs={"busy": busy},
            daemon=True,
        ).start()


class _GuardWatch:
    """Settles, once per run, whether the client runs the lane's guard (`lanehooks_guard`), a grace
    time after the first tool call the guard had to see. The operator's rule (Q152da67124): a lane
    with full access is stopped; any other goes on, shown as not guarded, and its starter is told."""

    def __init__(
        self,
        repo: Path,
        e: Any,
        full_access: bool,
        stop: Any,
        done: threading.Event,
        grace_s: float,
    ) -> None:
        self._repo, self._e, self._full, self._stop = repo, e, full_access, stop
        self._done, self._watch = done, LH.watch(Path(e.home), grace_s)
        self._timer: threading.Timer | None = None

    def event(self, ev: Any) -> None:
        if self._watch is None or self._timer is not None:
            return
        self._watch.event(ev, CLOCK.monotonic())
        if self._watch.asked_at is not None:
            self._timer = threading.Timer(self._watch.grace_s, self.settle)
            self._timer.daemon = True
            self._timer.start()

    def settle(self) -> None:
        if self._watch is not None and not self._done.is_set():
            self._judge(self._watch.asked_at + self._watch.grace_s)

    def ended(self, exit_code: int | None, signals: list[str]) -> None:
        """The run is over. One shorter than the grace time is judged now: a client that exited by
        itself with 0 waited for its hooks, so no later mark can come. After a stop or a crash a check
        may have been cut off, so nothing is said."""
        self.close()
        if exit_code == 0 and not signals and self._watch is not None:
            self._judge(float("inf"), over=True)

    def _judge(self, now: float, over: bool = False) -> None:
        verdict = self._watch.verdict(now)
        if not verdict:
            return
        why = GD.why(verdict)
        what = f"it goes on, guard {verdict}"
        if over:
            what = "it has ended" + (", with full access all the time" if self._full else "")
        elif why and self._full:  # first: no failed write may keep it running
            what = "it has full access, so it was stopped"
            self._stop(GD.SIGNAL, GD.SIGNAL, why)
        try:
            with REG.locked(self._repo, self._e.lane):
                REG.update(self._repo, self._e.lane, guard=verdict)
        except OSError as exc:  # a busy lock (LockTimeout) too: said, and the starter is still told
            sys.stderr.write(f"spawn: {self._e.lane}: guard {verdict}, not recorded: {exc}\n")
        if why and self._e.master:
            text = f"lane {self._e.lane}: {why}; {what}. `ddflow spawn status {self._e.lane}`"
            self._tell(text)

    def _tell(self, text: str) -> None:
        """The starter's inbox; what it does not take goes to the supervisor's log."""
        e = self._e
        try:
            sent, why = IB.send(self._repo, e.master, text, sender=e.lane, item=e.item)
        except OSError as exc:
            sent, why = None, str(exc)
        if sent is None:
            sys.stderr.write(f"spawn: {e.master} was not told ({why}): {text}\n")

    def close(self) -> None:
        """The stream is over: no judgement starts any more, and one under way is waited for, so it
        never writes an entry it read before the end over the recorded end."""
        self._done.set()
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()


def _heard(wd: WD.Watchdog, guard: _GuardWatch, handle: Any = None) -> Any:
    """What every event of the lane's stream is shown to."""

    def event(ev: Any) -> None:
        wd.touch(CLOCK.monotonic(), WD.label(ev), getattr(handle, "skipped", 0))
        guard.event(ev)

    return event


def _drain(tee, handle, driver, cfg, t, log, e, signals, guard):
    """Read the lane's stream to its end under the budget stop. Returns the timer that stops a lane
    the budget only INTERRUPTED (the caller cancels it), or None. The watchdog and the guard's
    judgement are stood down in a finally: neither outlives the run, also when reading it raised."""
    escalate = None
    try:
        verdict = BS.enforce(
            tee, handle, budget_usd=t.budget_usd, params=BS.Params.from_config(cfg), source="spawn",
            record=lambda kind, data: log.append(kind, e.item, data),
        )  # fmt: skip
        if verdict.outcome == BS.STOPPED:
            signals.append("budget_stopped")
            if (
                verdict.interrupts
            ):  # the adapter was only INTERRUPTED: stop it for good after the grace
                escalate = threading.Timer(
                    BS.Params.from_config(cfg).stop_grace_s, _stop_if_running, (driver, handle, cfg)
                )
                escalate.daemon = True
                escalate.start()
        for _ in tee.events(handle):  # whatever the budget stop did not read
            pass
    finally:
        guard.close()
    return escalate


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
    early_term: list[int] = []
    signal.signal(signal.SIGTERM, lambda *_: early_term.append(1))  # until the agent runs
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
    r = LN.launch(req)
    if isinstance(r, LN.Refused):
        return _fail(repo, e, log, cfg, "refused", "; ".join(r.reasons)[:500])
    handle, driver = r.handle, r.driver
    pid = int(driver.status(handle).pid or 0)
    REG.update(
        repo,
        lane,
        state=REG.RUNNING,
        lane_pid=pid,
        guard="",
        **_self(),
    )  # a stop signals THIS pid (the job's shell wrapper that ``run`` recorded is not the signal's target)
    signals: list[str] = []
    stopped: list[str] = []
    details: list[
        str
    ] = []  # why the stop that won happened (the watchdog's sentence), for the end record
    stop_lock = (
        threading.RLock()
    )  # the watchdog thread and the SIGTERM handler (main thread: re-entrant) may both ask

    def stop(why: str, sig: str = "operator_stopped", detail: str = "") -> bool:
        """A stop: the interrupt first (the Lane contract), the stop after the grace when the agent
        is still running; an adapter without an interrupt is stopped at once. ``sig`` is the end
        class's signal: an operator's stop by default, `idle_timeout` from the watchdog."""
        with stop_lock:  # check-and-record is one step: the FIRST stop's reason and signal win
            if stopped:
                return False
            stopped.append(why)
            signals.append(sig)
            if (
                detail
            ):  # recorded BEFORE the stop below blocks: the end record may be built right after it
                details.append(detail)
        caps = getattr(handle, "capabilities", frozenset())
        if "interrupt" in caps and callable(getattr(driver, "interrupt", None)):
            try:
                driver.interrupt(handle)
                t = threading.Timer(cfg.lanes.stop_grace_s, _stop_if_running, (driver, handle, cfg))
                t.daemon = True
                t.start()
                return True
            except (OSError, RuntimeError):  # the agent just exited, or no thread: stop it now
                pass
        driver.stop(handle, cfg.lanes.stop_grace_s)
        return True

    signal.signal(signal.SIGTERM, lambda *_: stop("sigterm"))
    if early_term:  # stopped while the agent was starting (checked AFTER the handler is in place)
        stop("sigterm")
    if REG.stop_requested(repo, lane):  # a `spawn stop` asked while this process was starting
        stop("marker")
    wd = WD.Watchdog(cfg.lanes.run_idle_s, cfg.lanes.run_wall_s, CLOCK.monotonic())
    done = threading.Event()
    guard = _GuardWatch(repo, e, t.full_access, stop, done, cfg.lanes.guard_grace_s)

    tee = Tee(
        driver,
        repo,
        lane,
        cfg.spawn.event_log_bytes,
        _heard(wd, guard, handle),
        lambda sid: record_session(repo, lane, t.harness, sid, agent=e.holder or lane),
    )
    seen = functools.partial(WD.evidence, wd, CLOCK.monotonic, handle, pid)
    _start_watchdog(wd, stop, done, WD.item_busy(repo, e.item, CLOCK.wall), seen)
    escalate = _drain(tee, handle, driver, cfg, t, log, e, signals, guard)
    if escalate is not None:
        escalate.cancel()
    status = _wait_exit(driver, handle, cfg.lanes.stop_grace_s)
    guard.ended(status.exit_code, signals)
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
            detail=details[0] if details else "",
        )
    except TimeoutError as exc:  # the log lock stayed busy through every retry (B9026090c5d)
        data, end_failed = None, f"end record not written: {exc}"[:300]
        sys.stderr.write(f"spawn: {end_failed}; `ddflow spawn stop {lane}` settles it\n")
    _release_if_transient(repo, e, lane, data)
    driver.stop(handle)  # reaps and removes the private files
    left = cleanup_report(PR.resolve(t.harness, repo), Path(e.home))
    if left:  # the lane ended, but something of it may still run: said, never dropped
        sys.stderr.write(f"spawn: {left}\n")
    r.release()
    REG.clear_stop(repo, lane)
    if end_failed:  # stays unsettled on purpose: `spawn stop` settles it from the stream
        REG.update(repo, lane, detail=end_failed)
        return O.FAIL
    REG.update(
        repo, lane, state=REG.ENDED, ended_at=CLOCK.wall(),
        detail=end_failed
        or f"{(data or {}).get('class', status.state)}; {tee.dropped} event(s) not kept"
        + (f"; {left}" if left else ""),
    )  # fmt: skip
    _follow_up(repo, lane, e, data, tee.seen, cfg)
    return O.OK


def cleanup_report(ext: Any, home: Path) -> str:
    """Clean the lane's home up and return what could NOT be ended ("" when all was): what the
    extension's report names so, or that no cleanup ran because the harness's lane extension
    could not be resolved."""
    if isinstance(ext, Result):
        return f"lane cleanup not run: {ext.detail}"[:300]
    return "; ".join(PR.not_ended(ext.cleanup(home)))[:600]


def main(argv: list[str] | None = None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if len(a) != ARGS:
        sys.stderr.write("usage: python -m ddflow.api.spawn_supervise <repo> <lane>\n")
        return O.NOTHING
    return supervise(Path(a[0]), a[1])


if __name__ == "__main__":
    sys.exit(main())
