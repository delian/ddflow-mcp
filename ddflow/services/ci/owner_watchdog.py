"""Suite-side watchdog: end the pytest session when its `ddflow ci run` owner is gone or past
the run's overall deadline (DX-ci-suite-owner-watchdog).

`ddflow ci run` runs the project's pytest in a child process. The child normally dies with its
owner, but a suite orphaned by a watcher that could not start -- or a run that somehow outlives
the process-group kill -- keeps running for hours and loads the host (`ddflow doctor` names it).
The run hands the suite two facts in the environment:

* ``DDFLOW_CI_OWNER_PID`` -- the pid of the `ddflow ci run` process;
* ``DDFLOW_CI_DEADLINE`` -- a ``time.monotonic()`` instant past which the run is over.

This module is also a pytest plugin (`tests/conftest.py` registers it). When BOTH variables are
present it polls the pid and the deadline on a daemon thread and ends the session the moment the
owner is gone or the deadline has passed. The per-test ``--timeout`` does not bound the whole
run; the deadline does. Stdlib only, because it runs in whatever interpreter the project's tests
use, and it does nothing without the handoff env: a plain ``pytest`` in a developer's shell is
never subject to a deadline it was not given. The abort is ``os._exit`` after the reason is
written to stderr: a graceful ``pytest.exit`` raised on the poll thread would die in that thread
and leave the suite running, where ``os._exit`` cannot.

``monotonic`` is the same steady clock across the processes of one boot, so the deadline the run
writes and the instant the suite compares agree without any clock discipline between them.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ...adapters import env as ENV
from ...adapters import fsio as FSIO
from ...adapters import proc as PROC
from ...adapters.clock import DEFAULT as CLOCK

#: The hooks pytest calls by name when this module is loaded with `-p`: nothing in ddflow calls
#: them, so the unreferenced-function census reads them here.
__all__ = ("pytest_configure", "pytest_unconfigure")

#: The pid of the `ddflow ci run` process that owns the suite.
OWNER_PID_VAR = "DDFLOW_CI_OWNER_PID"
#: The overall deadline as a ``time.monotonic()`` instant (same clock across a boot's processes).
DEADLINE_VAR = "DDFLOW_CI_DEADLINE"
#: Poll period of the watchdog thread: bounds how long an orphaned suite runs before it notices.
POLL_S = 0.5
#: The reason written for each trigger; a failing check's cause must be readable (never an exit
#: code alone).
OWNER_GONE = "the ddflow ci run that owns this suite is gone"
DEADLINE_PAST = "the ddflow ci run's overall deadline has passed"
#: A file the run names for the suite: the watchdog writes it when it ends the session at the
#: deadline, so the run knows the stage was cut without parsing the stage's output, where a test
#: may print the same words (Bbf2de58397). Not in the env: nothing is written.
CUT_FILE_VAR = "DDFLOW_CI_CUT_FILE"


def owner_env(deadline: float, owner_pid: int | None = None, cut_file: str = "") -> dict[str, str]:
    """The environment variables that arm the suite's watchdog for one run.

    ``deadline`` is a ``time.monotonic()`` instant; ``owner_pid`` defaults to this process's pid
    (the `ddflow ci run` that hands the deadline over is the owner); ``cut_file``, when given, is
    the file the watchdog writes if the deadline ends the session. ``repr`` of the float keeps
    the value exact across the process boundary."""
    env = {
        OWNER_PID_VAR: str(PROC.current_pid() if owner_pid is None else owner_pid),
        DEADLINE_VAR: repr(float(deadline)),
    }
    if cut_file:
        env[CUT_FILE_VAR] = cut_file
    return env


def was_cut(env: dict[str, str] | None) -> bool:
    """Whether the watchdog of a stage run with ``env`` ended it at the run's deadline: the cut
    file that env names holds that env's own deadline, as only this run's watchdog writes it
    (Bbf2de58397) -- a file some test wrote, or one from a watchdog armed with another deadline,
    is not this run's cut."""
    env = env or {}
    path, deadline = env.get(CUT_FILE_VAR, ""), env.get(DEADLINE_VAR, "")
    if not path or not deadline:
        return False
    try:
        if not deadline_passed(float(deadline)):  # checked on the run's own clock: a write made
            return False  # before the deadline (a test copying both values) is no cut
        return Path(path).read_bytes().strip() == deadline.encode()  # any other bytes: no cut
    except (OSError, ValueError):
        return False


def clear_cut(env: dict[str, str] | None) -> None:
    """Remove the cut file ``env`` names, so a stage is judged by its own watchdog's write."""
    if path := (env or {}).get(CUT_FILE_VAR, ""):
        Path(path).unlink(missing_ok=True)


def pid_alive(pid: int) -> bool:
    """Whether the process with ``pid`` is alive. ``pid <= 0`` is no process (`kill(0, 0)`
    probes the whole process group, and 0 is never an owner); a zombie -- a process that
    exited and awaits reaping -- is GONE, so its /proc state is read, not just its entry."""
    if pid <= 0:
        return False
    if not PROC.pid_exists(pid):
        return False
    return not _is_zombie(pid)


def _is_zombie(pid: int) -> bool:
    """Whether ``pid``'s /proc state is ``Z`` (exited, un-reaped): ``kill(pid, 0)`` still sees
    its entry, but the owner is gone. Without /proc (not Linux) it cannot be told: not a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        state = stat.rsplit(")", 1)[-1].split()[0]
    except (OSError, IndexError):
        return False
    return state == "Z"


def deadline_passed(deadline: float, now: float | None = None) -> bool:
    """Whether the run's overall deadline has passed at ``now`` (default the monotonic now)."""
    return (CLOCK.monotonic() if now is None else now) >= float(deadline)


def abort_reason(owner_pid: int, deadline: float, now: float | None = None) -> str:
    """Why the suite must end now: the owner gone, the deadline passed, or "" while it runs on."""
    if not pid_alive(owner_pid):
        return f"{OWNER_GONE} (pid {owner_pid})"
    if deadline_passed(deadline, now):
        return DEADLINE_PAST
    return ""


class _Watchdog:
    """One armed session: the handoff it was given and the thread that keeps watching it."""

    def __init__(self, owner_pid: int, deadline: float, cut_file: str = "") -> None:
        self.owner_pid = owner_pid
        self.deadline = deadline
        self.cut_file = cut_file
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(POLL_S):
            if reason := abort_reason(self.owner_pid, self.deadline):
                _abort(reason, self.cut_file, self.deadline)

    def stop(self) -> None:
        self._stop.set()


def _save_stderr() -> int | None:
    """The process's stderr fd, dup'ed now -- at arm time under `pytest_configure`, when fd 2 is
    still the caller's real stderr (pytest's `fd` capture redirects fd 2 only later, per test, and
    this dup keeps the real one). None when fd 2 cannot be dup'ed (closed on startup): the reason is
    simply not written then, the exit code still ends the run. Deferred from import time so a
    suite loaded with fd 2 closed imports clean (pytest's own capture `dup2`s onto fd 2 and runs)."""
    try:
        return PROC.duplicate_fd(2)
    except OSError:
        return None


def _abort(reason: str, cut_file: str = "", deadline: float = 0.0) -> None:
    """End the process now with the reason recorded: written to the stderr fd `_save_stderr` dups at
    arm time, not ``sys.stderr`` (under pytest's default `fd` capture both are the same redirected
    buffer ``os._exit`` would discard before pytest could flush it). The write must not be able to
    fail before the exit -- a closed pipe raises where a signal would not -- so the ``os._exit``
    below always runs. The exit is abrupt on purpose (see the module docstring): the suite cannot
    outlive this moment by one test. A deadline abort first writes ``cut_file`` (when the run named
    one) with the deadline it was handed, the run's own token (`was_cut` checks it), best effort:
    a write that fails only leaves the stage to be read by its exit -- failed, never passed."""
    if cut_file and reason == DEADLINE_PAST:
        try:
            FSIO.atomic_write(cut_file, repr(float(deadline)) + "\n", fsync=False)
        except OSError:
            pass
    fd = _state["stderr_fd"]
    if fd is not None:
        try:
            PROC.write_fd(fd, f"ddflow: {reason}\n".encode())
        except OSError:
            pass
    PROC.hard_exit(1)


def _handoff() -> _Watchdog | None:
    """The watchdog the environment arms, or None: absent or unparseable is NOT an error, it is a
    run ddflow did not hand this suite, and the suite goes unwatched rather than crash."""
    raw_pid = ENV.DEFAULT.get(OWNER_PID_VAR)
    raw_deadline = ENV.DEFAULT.get(DEADLINE_VAR)
    if raw_pid is None or raw_deadline is None:
        return None
    try:
        return _Watchdog(int(raw_pid), float(raw_deadline), ENV.DEFAULT.get(CUT_FILE_VAR) or "")
    except ValueError:
        return None


#: The plugin's state: ``active`` is the armed session, or None (a session a test starts inside
#: the armed session must not arm a second watchdog -- the run's own already stands), ``depth`` is
#: how the outer session's unconfigure knows to leave it alone, and ``stderr_fd`` is the fd
#: `_save_stderr` dups when the session arms. A mutable dict, not `global`, so the hooks mutate
#: state without rebinding a module name.
_state: dict = {"depth": 0, "active": None, "stderr_fd": None}


def pytest_configure(config) -> None:
    """Arm the watchdog when ddflow handed the suite to it; stand down otherwise and in any
    nested session (a ``pytest.main`` a test of the run starts)."""
    _state["depth"] += 1
    if _state["active"] is not None:
        return
    watchdog = _handoff()
    if watchdog is None:
        return
    _state["stderr_fd"] = _save_stderr()
    if reason := abort_reason(watchdog.owner_pid, watchdog.deadline):
        _abort(reason, watchdog.cut_file, watchdog.deadline)  # triggered at startup
    _state["active"] = watchdog
    threading.Thread(target=watchdog.run, name="ddflow-owner-watchdog", daemon=True).start()


def pytest_unconfigure(config) -> None:
    """Stop the watchdog when its own session ends; a nested session's unconfigure leaves it."""
    _state["depth"] = max(_state["depth"] - 1, 0)
    if _state["depth"] == 0 and _state["active"] is not None:
        _state["active"].stop()
        _state["active"] = None
