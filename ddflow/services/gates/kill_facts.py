"""Who ended a gate run: the sender of its SIGTERM/SIGHUP/SIGINT (KL-kill-cause).

Python's ``signal`` handlers cannot read ``si_pid``: a run killed by a harness timeout, a
supervisor or a stray ``kill`` recorded only "terminated by SIGTERM" and the three candidate
fixes (detach, a handler, the harness timeout) could not be ranked. On Linux
``signal.sigtimedwait`` returns the full ``siginfo``, so the run owner:

* blocks the three signals in the calling (main) thread, so a thread started afterwards
  inherits the block and the kernel leaves them pending for the watcher;
* reads them on a daemon watcher thread with ``sigtimedwait`` (sender pid and uid);
* names the sender from ``/proc/<pid>/comm|status`` and its ancestry, at once, before the
  sender can exit;
* wakes the main thread with ``SIGUSR2`` (a Python handler there raises the usual
  `RunTerminated`, so a blocking wait is interrupted as a real signal would).

Children inherit the signal mask across ``exec``, so `adapters.proc` clears the three
signals in every child (`inherit_unblocked`, a preexec_fn): the gate command must stay killable.
Where the facts cannot be had (not Linux, off the main thread) the plain handler runs and the
sender is recorded as ``unknown``, never omitted.
"""

from __future__ import annotations

import contextlib
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core.cutoff import CUT_OFF
from ...infra import proc as P

#: The signals a run's owner takes: a harness timeout, a hangup, a Ctrl-C.
CAPTURED = ("SIGTERM", "SIGHUP", "SIGINT")
#: How far up the process tree the sender's ancestry reads.
ANCESTRY_MAX = 5
#: Poll period of the watcher's wait, seconds: bounds how long a stopped run waits to join it.
POLL_S = 0.2
_PROC = Path("/proc")
_SPAWN = "SIGUSR2"  # the watcher's wake-up of the main thread; ddflow uses it nowhere else


def supported() -> bool:
    """Whether siginfo capture can work here: Linux, ``sigtimedwait``, the main thread."""
    return (
        sys.platform.startswith("linux")
        and hasattr(signal, "sigtimedwait")
        and hasattr(signal, "pthread_kill")
        and threading.current_thread() is threading.main_thread()
    )


def _comm(pid: int) -> str:
    try:
        return (_PROC / str(pid) / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _ppid(pid: int) -> int:
    try:
        for line in (
            (_PROC / str(pid) / "status").read_text(encoding="utf-8", errors="replace").splitlines()
        ):
            if line.startswith("PPid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def sender_facts(pid: int, uid: int | None = None) -> dict[str, Any]:
    """What /proc says of the process that sent the signal. ``pid`` 0 (the kernel or a
    sender outside this pid namespace) is ``sender: unknown``; a pid whose name cannot be
    read (it exited before we looked, or /proc hides it from this user) keeps its number and a
    ``sender_comm`` of ``unreadable``. Never empty: unknown is a value."""
    out: dict[str, Any] = {"sender_pid": int(pid)}
    if uid is not None:
        out["sender_uid"] = int(uid)
    if pid <= 0:
        return {**out, "sender": "unknown", "sender_comm": "unknown", "sender_ancestry": []}
    comm = _comm(pid)
    if not comm:
        return {**out, "sender": "unreadable", "sender_comm": "unreadable", "sender_ancestry": []}
    names, cur, seen = [], pid, set()
    while cur > 0 and cur not in seen and len(names) < ANCESTRY_MAX:
        seen.add(cur)
        name = _comm(cur)
        if not name:
            break
        names.append(name)
        cur = _ppid(cur)
    return {
        **out,
        "sender": "known",
        "sender_comm": comm,
        "sender_ancestry": names,
    }


def unknown_sender(why: str = "unknown") -> dict[str, Any]:
    """The sender of a kill nobody observed (a handler without siginfo, a child's death)."""
    return {"sender": "unknown", "sender_pid": 0, "sender_comm": why, "sender_ancestry": []}


def child_kill(evidence: dict[str, Any]) -> dict[str, Any]:
    """The kill facts of a gate COMMAND that died of a signal while its owner lived (a
    negative ``exit`` in the evidence): the sender of a signal a CHILD received is not
    observable by its parent (``waitpid`` reports only that it died), so it is recorded as
    ``unknown`` -- but the signal, how long the run lasted and how much of it was running
    (not queueing) are. ``{}`` when the command did not die of such a signal."""
    code = evidence.get("exit")
    if not isinstance(code, int) or isinstance(code, bool) or code >= 0:
        return {}
    try:
        name = signal.Signals(-code).name
    except ValueError:
        return {}
    if name not in CUT_OFF:
        return {}
    elapsed = float(evidence.get("elapsed_s") or 0.0)
    waited = float(evidence.get("waited_s") or 0.0)
    return {
        "signal": name,
        **unknown_sender("child"),
        "owner_alive": True,
        "elapsed_s": round(elapsed, 1),
        "lost_s": round(max(0.0, elapsed - waited), 1),
    }


def enabled(cfg: Any) -> bool:
    """`[gates].record_kill_facts` (on when the config carries none, as a bare test double)."""
    return bool(getattr(getattr(cfg, "gates", None), "record_kill_facts", True))


def child_kill_evidence(cfg: Any, evidence: dict[str, Any]) -> dict[str, Any]:
    """``{"kill": facts}`` for a gate command that died of a signal, else ``{}``."""
    kill = child_kill(evidence) if enabled(cfg) else {}
    return {"kill": kill} if kill else {}


def terminated_evidence(started_on: str, signame: str, facts: dict[str, Any] | None) -> dict:
    """The evidence of a run its owner saw terminated: the tree it started on, the signal
    (``terminated_by``, as before) and, when recorded, the ``kill`` facts."""
    return {
        "started_tree_sha": started_on,
        "terminated_by": signame,
        **({"kill": facts} if facts else {}),
    }


def owner_alive(owner_pid: int) -> bool:
    """Whether the process that launched the run (its parent when it started) still lives
    and is still the parent: False once it died (the run was reparented)."""
    if owner_pid <= 1:
        return False
    return P.parent_pid() == owner_pid and _comm(owner_pid) != ""


class Watch:
    """One run's signal capture. ``facts(signame)`` is the evidence ``kill`` dict."""

    def __init__(self, record: bool = True) -> None:
        self.record = record
        self.started = CLOCK.monotonic()
        self.owner_pid = P.parent_pid()
        self._sender: dict[str, Any] | None = None
        self._at = 0.0

    def facts(self, signame: str) -> dict[str, Any]:
        """The kill's facts for ``signame``; the sender is ``unknown`` when none was read."""
        elapsed = round((self._at or CLOCK.monotonic()) - self.started, 1)
        return {
            "signal": signame,
            **(self._sender or unknown_sender()),
            "owner_alive": owner_alive(self.owner_pid),
            "elapsed_s": elapsed,
            "lost_s": elapsed,  # a run with no verdict: all of its wall time is lost
        }


def _signums() -> list[int]:
    return [int(getattr(signal, n)) for n in CAPTURED if hasattr(signal, n)]


@contextlib.contextmanager
def capturing(
    raise_in_main: Callable[[Watch, str], BaseException], record: bool | Callable[[], bool] = True
) -> Iterator[Watch]:
    """Capture the sender of TERM/HUP/INT for the body's duration.

    ``record`` may be a callable, read once the fallback handlers stand (so a slow config read
    cannot leave a window with no handler). ``raise_in_main(watch, signame)`` builds the exception the main thread raises when one
    arrives. Plain handlers always stand as the fallback (a signal delivered to a thread
    that does not block it, or where capture is unsupported, raises the same exception with
    the sender ``unknown``). The previous handlers and signal mask are restored on exit."""
    w = Watch(True if callable(record) else bool(record))
    if threading.current_thread() is not threading.main_thread():
        yield w  # signals cannot be set off the main thread
        return
    pending: list[tuple[int, dict[str, Any]]] = []

    def fallback(signum, _frame):
        w._at = CLOCK.monotonic()
        raise raise_in_main(w, signal.Signals(signum).name)

    saved: dict[int, Any] = {}
    try:
        for n in CAPTURED:
            if hasattr(signal, n):
                saved[int(getattr(signal, n))] = signal.signal(getattr(signal, n), fallback)
        if callable(record):
            w.record = record = bool(record())
        if record and supported():
            with _watching(w, pending, raise_in_main):
                yield w
        else:
            yield w
    finally:
        for num, old in saved.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(num, old)


@contextlib.contextmanager
def _watching(w: Watch, pending: list, raise_in_main) -> Iterator[None]:
    """Block the signals here and read them with ``sigtimedwait`` on a watcher thread."""
    nums = _signums()
    stop = threading.Event()
    main_id = threading.get_ident()
    wake = int(getattr(signal, _SPAWN))

    def on_wake(_signum, _frame):
        if pending:
            num, sender = pending[0]
            w._sender, w._at = sender, CLOCK.monotonic()
            raise raise_in_main(w, signal.Signals(num).name)

    def watch() -> None:
        while not stop.is_set():
            try:
                info = signal.sigtimedwait(nums, POLL_S)
            except (OSError, ValueError):
                return
            if info is None:
                continue
            pending.append((info.si_signo, sender_facts(info.si_pid, info.si_uid)))
            signal.pthread_kill(main_id, wake)
            return

    old_wake = signal.signal(wake, on_wake)
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, nums)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [wake])  # the wake-up must reach this thread
    t = threading.Thread(target=watch, name="kill-facts", daemon=True)
    try:
        t.start()
        yield
    finally:
        try:
            stop.set()
            t.join(timeout=POLL_S * 5)
        finally:
            # Unblock FIRST so a signal still pending reaches the restored handlers, then
            # drop the wake handler; nested so a RunTerminated raised by the wake that is
            # still in flight cannot skip either.
            try:
                signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            finally:
                signal.signal(wake, old_wake)
