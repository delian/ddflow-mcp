"""One start of a spawned lane's client, watched to its end (`api.spawn_supervise` decides what
follows): the events copy, the guard's judgement, the startup, silence and wall bounds, the stop
and the clean-up. A start that hung at startup with nothing observed says so (``_Attempt.hung``),
so the supervisor may start the lane again (fix-B-kilo-run-startup-hang)."""

from __future__ import annotations

import functools
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import proc as _proc
from ..adapters.clock import DEFAULT as CLOCK
from ..core.secret_shapes import session_secret_patterns
from ..services import inbox as IB
from ..services import jobs as J
from ..services.lane_driver import Result
from ..services.lanes import budgetstop as BS
from ..services.lanes import launch as LN
from ..services.lanes import prepare as PR
from ..services.lanes import registry as REG
from ..services.lanes import startup as SU
from ..services.lanes import watchdog as WD
from ..services.swarm import lanehooks as LH
from ..services.swarm import lanehooks_guard as GD
from .lane_backend import record_session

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


def _self() -> dict[str, Any]:
    """This process as the registry's supervisor: its pid and kernel start time (the identity a
    ``spawn stop`` proves before it signals anything)."""
    pid = _proc.current_pid()
    return {"supervisor_pid": pid, "supervisor_start": J.proc_start(pid)}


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


#: The stop's name when the startup limit fired: the one stop after which a lane may start again.
HUNG = "watchdog-start"


def _start_watchdog(
    wd: WD.Watchdog,
    stop: Any,
    done: threading.Event,
    busy: Any,
    evidence: Any,
    probe: Any,
    keep: Any,
) -> None:
    """Start the startup, silence and wall bounds' thread: when one fires the lane is stopped with
    its signal (`startup_hang` or `idle_timeout`) and the sentence goes to the end record (only if
    that stop WON). ``keep`` writes a startup hang's evidence while its processes still run."""

    def fired(kind: str) -> object:
        if kind == "start":
            said = WD.detail(kind, wd.start_s) + evidence()
            failed = LN._Failures()  # whatever failed, the hung lane is still stopped
            with failed:
                keep(said)
            for exc in failed.errors:
                sys.stderr.write(f"spawn: hang evidence not kept: {type(exc).__name__}: {exc}\n")
            if probe() != SU.QUIET:  # asked again: writing the evidence took time
                return False
            return stop(HUNG, "startup_hang", said)
        bound = wd.wall_s if kind == "wall" else wd.idle_s
        return stop(f"watchdog-{kind}", "idle_timeout", WD.detail(kind, bound) + evidence())

    if wd.idle_s or wd.wall_s or wd.start_s:
        threading.Thread(
            target=WD.run,
            args=(wd, CLOCK.monotonic, fired, done),
            kwargs={"busy": busy, "probe": probe},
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


def _heard(wd: WD.Watchdog, guard: _GuardWatch) -> Any:
    """What every event of the lane's stream is shown to."""

    def event(ev: Any) -> None:
        wd.touch(CLOCK.monotonic(), WD.label(ev))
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


@dataclass
class _Attempt:
    """One start of the lane's client, run to its end."""

    signals: list[str]
    stopped: list[str]  #: the stop that won, "" none
    details: list[str]  #: why it happened (the watchdog's sentence), for the end record
    tee: Tee
    status: Any
    hung: bool  #: it hung at startup and nothing shows it did anything a new start would repeat


@dataclass
class _Lane:
    """What every start of one lane shares."""

    repo: Path
    e: Any
    t: Any
    cfg: Any
    log: Any
    asked: list[int]  #: a SIGTERM arrived (`spawn stop`): never start again
    stop: list[Any]  #: the running attempt's stop, for the signal handler
    evidence: list[str]  #: the files the startup hangs left

    def sigterm(self, *_: Any) -> None:
        self.asked.append(1)
        if self.stop:
            self.stop[-1]("sigterm")

    def keep(self, r: Any, pid: int, said: str) -> None:
        """A startup hang's evidence; a failure to write it is said and never stops the stop."""
        secrets = (
            *r.prep.spec.secret_env.values(),
            *getattr(r.handle, "secrets", ()),  # every value the driver handed the client
        )
        patterns = session_secret_patterns(self.cfg.session, self.cfg.log.redact_builtin_shapes)
        try:
            path = SU.keep_evidence(
                self.repo, self.e.lane, pid=pid, home=Path(self.e.home), secrets=secrets,
                patterns=tuple(patterns), said=said,
            )  # fmt: skip
        except OSError as exc:
            sys.stderr.write(f"spawn: {self.e.lane}: hang evidence not kept: {exc}\n")
            return
        # written so the log's redaction leaves it readable: it masks a path under $HOME and the
        # host name inside a lane id (the record's `lane` field says which lane this is)
        self.evidence.append(f"{REG.DIR.as_posix()}/<lane>{path.name.removeprefix(self.e.lane)}")

    def run(self, r: Any) -> _Attempt:
        """Watch one started client until it ends."""
        repo, e, t, cfg = self.repo, self.e, self.t, self.cfg
        lane = e.lane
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
        details: list[str] = []
        stop_lock = (
            threading.RLock()
        )  # the watchdog thread and the SIGTERM handler (main thread: re-entrant) may both ask

        def stop(why: str, sig: str = "operator_stopped", detail: str = "") -> bool:
            """A stop: the interrupt first (the Lane contract), the stop after the grace when the
            agent is still running; an adapter without an interrupt is stopped at once. ``sig`` is
            the end class's signal: an operator's stop by default, the watchdog's own."""
            with stop_lock:  # check-and-record is one step: the FIRST stop's reason and signal win
                if stopped:
                    return False
                stopped.append(why)
                signals.append(sig)
                if (
                    detail
                ):  # recorded BEFORE the stop below blocks: the end record may be built right after
                    details.append(detail)
            caps = getattr(handle, "capabilities", frozenset())
            if "interrupt" in caps and callable(getattr(driver, "interrupt", None)):
                try:
                    driver.interrupt(handle)
                    timer = threading.Timer(
                        cfg.lanes.stop_grace_s, _stop_if_running, (driver, handle, cfg)
                    )
                    timer.daemon = True
                    timer.start()
                    return True
                except (OSError, RuntimeError):  # the agent just exited, or no thread: stop it now
                    pass
            driver.stop(handle, cfg.lanes.stop_grace_s)
            return True

        self.stop.append(stop)
        if self.asked:  # stopped while the agent was starting (checked AFTER the stop is in place)
            stop("sigterm")
        if REG.stop_requested(repo, lane):  # a `spawn stop` asked while this process was starting
            stop("marker")
        hook = LH.watch(Path(e.home), cfg.lanes.guard_grace_s)
        judged = SU.can_judge(bool(r.prep.spec.stream_rules), hook is not None)
        wd = WD.Watchdog(
            cfg.lanes.run_idle_s,
            cfg.lanes.run_wall_s,
            CLOCK.monotonic(),
            start_s=cfg.lanes.run_start_s if judged else 0,
        )
        done = threading.Event()
        guard = _GuardWatch(repo, e, t.full_access, stop, done, cfg.lanes.guard_grace_s)
        probe = SU.Probe.begin(
            handle=handle, pid=pid, mark=hook.mark if hook else None,
            laid=hook.laid if hook else None, log=self.log.shard,
        )  # fmt: skip
        tee = Tee(
            driver,
            repo,
            lane,
            cfg.spawn.event_log_bytes,
            _heard(wd, guard),
            lambda sid: record_session(repo, lane, t.harness, sid, agent=e.holder or lane),
        )
        seen = functools.partial(WD.evidence, wd, CLOCK.monotonic, handle, pid)
        busy = WD.item_busy(repo, e.item, CLOCK.wall)
        _start_watchdog(wd, stop, done, busy, seen, probe, functools.partial(self.keep, r, pid))
        escalate = _drain(tee, handle, driver, cfg, t, self.log, e, signals, guard)
        if escalate is not None:
            escalate.cancel()
        status = _wait_exit(driver, handle, cfg.lanes.stop_grace_s)
        self.stop.clear()
        # asked again after the end: whatever arrived while it was being stopped counts
        hung = stopped[:1] == [HUNG] and not probe.client_acted() and not _acted(tee.seen)
        if not hung:
            guard.ended(status.exit_code, signals)
        return _Attempt(signals, stopped, details, tee, status, hung)


def _acted(events: list[Any]) -> bool:
    """A stream event that shows the client did something (an `error` printed while it was being
    stopped does not)."""
    return any(ev.event != "error" for ev in events)


def _dispose(repo: Path, e: Any, t: Any, r: Any) -> str:
    """End one start completely: the process, what it left under the home, the endpoint's slots."""
    r.driver.stop(r.handle)  # reaps and removes the private files
    left = cleanup_report(PR.resolve(t.harness, repo), Path(e.home))
    if left:  # the lane ended, but something of it may still run: said, never dropped
        sys.stderr.write(f"spawn: {left}\n")
    r.release()
    return left


def cleanup_report(ext: Any, home: Path) -> str:
    """Clean the lane's home up and return what could NOT be ended ("" when all was): what the
    extension's report names so, or that no cleanup ran because the harness's lane extension
    could not be resolved."""
    if isinstance(ext, Result):
        return f"lane cleanup not run: {ext.detail}"[:300]
    return "; ".join(PR.not_ended(ext.cleanup(home)))[:600]
