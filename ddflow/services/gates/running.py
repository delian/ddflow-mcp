"""A started command gate run always ends in a recorded outcome (B58842554a7).

`gate run` appends `gate.started`, then runs for minutes. If its process is killed (the
tool timeout, a harness background limit, a SIGKILL) nothing ever records the outcome: the
gate reads as never run, and the output went nowhere. Two defences:

* a started-marker, `.ddflow/runs/<item>/<gate>.running.<pid>.json`, written before the
  command and removed once an outcome is recorded (machine-local, git-ignored with the
  logs), so a LATER call can tell a run that died from one still going;
* a catchable termination (SIGTERM, SIGHUP) is turned into an exception the runner turns
  into an `unavailable` record with the reason, before the process exits.

`dead_runs` is the sweeper's list: the markers whose process is gone on this host.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from ...core import clock
from ...infra import fsio
from ...infra import hostinfo as H
from ..jobs import alive, proc_start
from .kill_facts import Watch, capturing
from .runner import RUNS_DIR

#: The files `cancel` keeps beside a marker: who may cancel the run, and who did.
BESIDE = ("owner", "cancel")


class UnreadableMarker(ValueError):
    """A run's marker is there and cannot be read: whether the run lives is not known."""


class RunTerminated(KeyboardInterrupt):
    """The run's process was asked to end (SIGTERM, SIGHUP) before its command finished."""

    def __init__(self, signame: str, facts: dict | None = None, by: str = ""):
        super().__init__(signame)
        self.signame = signame
        #: Who cancelled the run (`gates.cancel`), "" when nobody did, or nobody asked.
        self.by = by
        #: The kill's facts (sender, ancestry, elapsed: `kill_facts.Watch.facts`), or None
        #: when `[gates].record_kill_facts` is off.
        self.facts = facts


@dataclass
class Marker:
    item: str
    gate: str
    pid: int
    pid_start: str
    host: str
    at: str
    path: str = ""
    sha: str = ""  #: the tree identity the run started on ("" for a marker written before this)
    expected_s: int = 0  #: the run's expected duration in seconds (0 = unknown): a live run
    #: past it is no longer work in flight, so the watchdog stops treating its lane as busy
    #: (a run that outran its expected duration is as dead as one whose process ended).


def _dir(repo: Path, item: str) -> Path:
    return Path(repo) / ".ddflow" / RUNS_DIR / item


def span_s(budget_s: float, suite_wait_s: float) -> int:
    """The ``expected_s`` of a run that may queue for a host suite slot: its budget and the
    slot wait, twice (`suitelock.hold` starts the wait afresh at the head of the line). The one
    computation `gate run` and `ci run` share."""
    return int(budget_s + 2 * max(0, suite_wait_s))


def mark_started(
    repo: Path, item: str, gate: str, sha: str = "", expected_s: int = 0
) -> Marker | None:
    """Write this process's started-marker. None where it cannot be written: advisory, the
    run goes on (the sweeper then has nothing to find, as before). ``expected_s`` is how
    long this run is expected to take (0 = unknown); the watchdog reads it so a run that
    outlives its expected duration is not mistaken for legitimate work in flight."""
    pid = os.getpid()
    m = Marker(
        item,
        gate,
        pid,
        proc_start(pid),
        H.hostname(),
        clock.now_iso(),
        sha=sha,
        expected_s=expected_s,
    )
    try:
        fsio.ensure_ignored_dir(
            Path(repo) / ".ddflow" / RUNS_DIR,
            comment="gate run output logs: machine-local, never committed",
        )
        d = _dir(repo, item)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{gate}.running.{pid}.json"
        m.path = str(path)
        fsio.replace_text(path, json.dumps(asdict(m)), fsync=False)
    except OSError:
        return None
    return m


def clear_started(m: Marker | None) -> None:
    """Remove the marker, and what `cancel` wrote beside it."""
    if m is not None and m.path:
        path = Path(m.path)
        path.unlink(missing_ok=True)
        for what in BESIDE:
            path.with_name(f"{m.gate}.{what}.{m.pid}.json").unlink(missing_ok=True)


def _read(path: Path) -> Marker | None:
    try:
        d = json.loads(path.read_text("utf-8"))
        return Marker(**{**d, "path": str(path)})
    except (OSError, ValueError, TypeError):
        return None


def dead_runs(repo: Path, item: str = "") -> list[Marker]:
    """Markers (of ``item``, else every item) whose process no longer exists on this host.
    One on another host is not judged from here, nor is an unreadable one. A pid now
    held by a different process (its start time differs) is dead for this run: swept."""
    root = Path(repo) / ".ddflow" / RUNS_DIR
    dirs = (
        [root / item]
        if item
        else ([p for p in root.iterdir() if p.is_dir()] if root.is_dir() else [])
    )
    out: list[Marker] = []
    for d in dirs:
        for path in sorted(d.glob("*.running.*.json")) if d.is_dir() else []:
            m = _read(path)
            if m is None or not H.same_host(m.host):
                continue
            if m.pid > 0 and not _is_live(m):
                out.append(m)
    return out


def gate_run_for_pid(repo: Path, pid: int) -> Marker | None:
    """The live gate run on THIS host whose process is ``pid``, else None (Bdc36133113).

    The question a lane kill-guard asks before it lets an agent's kill command reach ``pid``:
    a kilo agent's shell was SIGTERMing detached gate runs. The running registry is the
    truth (pid and start time verified, so a reused pid does not match); a process
    environment is not, since `/proc/<pid>/environ` never shows a later edit.
    Raises `UnreadableMarker` when a marker whose NAME carries ``pid`` is there and cannot be
    read; one that vanished meanwhile is a run that ended."""
    root = Path(repo) / ".ddflow" / RUNS_DIR
    if pid <= 0 or not root.is_dir():
        return None
    for path in sorted(root.glob("*/*.running.*.json")):
        m = _read(path)
        if m is None and path.name.endswith(f".running.{pid}.json") and path.exists():
            raise UnreadableMarker(f"{path} cannot be read")
        if m is not None and m.pid == pid and H.same_host(m.host) and _is_live(m):
            return m
    return None


def live_runs(repo: Path, item: str) -> list[Marker]:
    """Markers of ``item`` whose process is still alive on this host (the reverse of
    `dead_runs`): a running gate is work in flight, whatever commit it runs on. A marker
    with no recorded start time is ambiguous (the pid may have been reused), so it is not
    read as live."""
    d = _dir(repo, item)
    if not d.is_dir():
        return []
    out: list[Marker] = []
    for path in sorted(d.glob("*.running.*.json")):
        m = _read(path)
        if m is not None and m.pid_start and H.same_host(m.host) and _is_live(m):
            out.append(m)
    return out


def _unproven_run(repo: Path, item: str) -> bool:
    """Whether a process lives that a marker of ``item`` NAMES but cannot prove to be its own: the
    marker cannot be read, or has no start time (a host without /proc knows none)."""
    for path in _dir(repo, item).glob("*.running.*.json"):
        m, pid = _read(path), path.name.split(".")[-2]
        unproven = m is None or (not m.pid_start and H.same_host(m.host))
        if unproven and pid.isdecimal() and alive(int(pid)):
            return True
    return False


def running_since(repo: Path) -> Callable[[str], float]:
    """The liveness probe of the lane ledger (`lanes.ledger.build`): since when the newest live
    process recorded for an item runs (0: none; one whose marker does not prove it, or
    names no readable time: since for ever)."""

    def since(item: str) -> float:
        if not item:
            return 0.0
        starts = [clock.epoch(m.at, default=1.0) for m in live_runs(repo, item)]
        return max(starts) if starts else float(_unproven_run(repo, item))

    return since


def in_flight(repo: Path, item: str, now: float) -> bool:
    """``item`` has a live registered run still WITHIN its expected duration: work in flight,
    so a lane waiting on it is neither idle nor stalled. A live run past its expected duration,
    or one that recorded none (``expected_s`` 0), is not in flight: the one rule the health
    judge and the lane supervisor's silence bound share."""
    return any(
        m.expected_s > 0 and now - clock.epoch(m.at) < m.expected_s for m in live_runs(repo, item)
    )


def _is_live(m: Marker) -> bool:
    now = proc_start(m.pid) if m.pid_start else ""
    return alive(m.pid) and not (m.pid_start and now and now != m.pid_start)


def live_run(repo: Path, item: str, gate: str, sha: str) -> Marker | None:
    """A run of ``gate`` on ``item`` still going on THIS host for the SAME ``sha`` (the tree
    identity), else None: a second one would only race the first for the one outcome
    (DX-gate-run-same-commit-live). A run on another commit is not this one's twin, and
    neither is a marker with no recorded sha or one on another host (not judged from here)."""
    d = _dir(repo, item)
    if not sha or not d.is_dir():
        return None
    for path in sorted(d.glob(f"{gate}.running.*.json")):
        m = _read(path)
        if m and m.sha == sha and m.pid != os.getpid() and H.same_host(m.host) and _is_live(m):
            return m
    return None


def live_run_any(repo: Path, item: str, gate: str) -> Marker | None:
    """A run of ``gate`` on ``item`` still going on THIS host on ANY commit, else None. A
    review locks the ITEM's gate (its record is per item, not per commit), so any live
    review races for that one record whatever commit it covers -- unlike a command gate run,
    which locks the exact tree (`live_run`) because a run on a newer tree is a new run."""
    d = _dir(repo, item)
    if not d.is_dir():
        return None
    for path in sorted(d.glob(f"{gate}.running.*.json")):
        m = _read(path)
        if m and m.pid != os.getpid() and H.same_host(m.host) and _is_live(m):
            return m
    return None


def claim_started(
    repo: Path,
    item: str,
    gate: str,
    sha: str,
    *,
    same_commit: bool = True,
    expected_s: int = 0,
) -> tuple[Marker | None, Marker | None]:
    """(marker, twin): claim the started-marker for a run of ``gate`` on ``item`` at
    ``sha``, serialised across processes so of two runs started together exactly one sees
    the other's marker. With ``same_commit`` (a command gate run) only a run on the SAME
    tree is a twin; with ``same_commit=False`` (a review) any live run of the item's gate
    is. The first starter gets ``(marker, None)`` -- it goes on and clears the marker when
    done -- and the second gets ``(None, twin)`` -- the live marker it must refuse.
    ``(None, None)`` means no marker could be written (the run that would refuse a
    concurrent twin cannot): the caller decides whether to refuse or run without the lock.
    Shared by a command gate run and a review (B8664a1e0c6)."""
    with start_lock(repo, item, gate):
        twin = live_run(repo, item, gate, sha) if same_commit else live_run_any(repo, item, gate)
        if twin is None:
            return mark_started(repo, item, gate, sha, expected_s), None
        return None, twin


@contextlib.contextmanager
def start_lock(repo: Path, item: str, gate: str) -> Iterator[None]:
    """Serialise "mark, then look for a twin" across processes (an flock on a per-gate file),
    so of two runs started together exactly one sees the other's marker. The holder keeps it
    for milliseconds and the kernel drops it if the holder dies, so waiting is unbounded.
    Advisory only where the lock file cannot be opened: the check then goes on unlocked."""
    try:
        lock = fsio.file_lock(_dir(repo, item) / f"{gate}.lock")
        lock.__enter__()
    except OSError:
        yield
        return
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


@contextlib.contextmanager
def terminating(
    record_facts: bool | Callable[[], bool] = True, by: Callable[[], str] = str
) -> Iterator[None]:
    """While active, SIGTERM, SIGHUP and SIGINT raise `RunTerminated` in the main thread
    instead of ending the process unrecorded. With ``record_facts`` the signals are read with
    ``sigtimedwait`` so the exception names the sender (`kill_facts`, KL-kill-cause). A no-op
    off the main thread (signals cannot be set there) and where the signals do not exist."""

    def build(watch: Watch, signame: str) -> BaseException:
        # asked when the signal arrives: the run clears its marker, and the request with it, on
        # its way out
        return RunTerminated(signame, watch.facts(signame) if watch.record else None, by())

    with capturing(build, record_facts):
        yield
