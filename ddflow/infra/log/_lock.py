"""Append-lock helpers: the re-entrant flock guard and holder introspection."""

from __future__ import annotations

import contextlib
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from .. import fsio
from ._busy import Bound, current
from ._ticket import _locked_by_other, fair_lock, holder, holder_text, queue_length, queue_text

#: Transaction depth per (pid, thread, lock path), NOT per EventLog instance.
#: `fcntl.flock` is per-open-file-description, so a second `os.open` of the same file
#: on the SAME thread blocks forever against the lock that thread already holds. Two
#: EventLog objects for one repo in one process is entirely reasonable and happens
#: today, so the guard has to be keyed on what actually identifies the lock AND the
#: thread: re-entry on the same thread is the deadlock case; a DIFFERENT thread is a
#: different writer and must park on the flock like another process (Bf7f6540615).
_HELD: dict[tuple[int, int, str], int] = {}


def events_lock(root: Path | str) -> Path:
    """The append lock of the log of the project at ``root``."""
    return Path(root) / ".ddflow" / "events.lock"


def _held_key(path: Path) -> tuple[int, int, str]:
    # threading.get_ident() values are unique only among LIVE threads and can be
    # recycled once a thread exits. This is safe because every release path cleans
    # `_HELD[key]` in a finally, so a recycled ident cannot meet a stale entry --
    # UNLESS a thread were killed mid-`transaction()` without its finally running
    # (pthread_cancel-style death, unreachable from Python exceptions or any managed
    # code path here). Transactions must therefore never be abandoned mid-hold by a
    # killed thread; there is no reclamation for that, by design.
    return (os.getpid(), threading.get_ident(), str(path))


def _holder_note(path: Path) -> str:
    """Who holds the flock on `path` right now, from the kernel; '' when it cannot say.

    flock cannot say who owns a lock, but Linux lists every flock in /proc/locks with the
    holder's pid and the file's device and inode. Asking the kernel costs the hot path
    nothing and writes nothing: an earlier design had each holder write a note INTO the
    lock file, which put per-writer bytes into a file that an un-adopted project commits
    (no `.ddflow/.gitignore` yet), where two clones' notes conflict on merge.

    Best effort and never raises: this runs while a TimeoutError is being built. Other
    platforms (no /proc/locks) and a lock released meanwhile give ''; a lock still held
    whose holder is not in /proc/locks (another pid namespace, or a scan that kept missing
    it) gives 'Holder unknown (...)', never silence.
    """
    try:
        want = _lock_id(path)
        if not Path("/proc/locks").exists():
            return ""
    except OSError:
        return ""
    # /proc/locks is served in several chunks and is not a snapshot: under heavy flock
    # traffic (a parallel test run) entries move between chunks and a live holder is
    # skipped by a single read (bug Bf540195aec; ~14% of scans missed it in a
    # reproduction). So scan again, within a small budget, before giving up.
    t0 = time.monotonic()
    deadline = t0 + _HOLDER_SCAN_S
    scans = 0
    while True:
        scans += 1
        try:
            pid = _locks_holder(want)
        except (OSError, ValueError):
            # could not read the table: say so if the lock is still held, else say nothing
            return " Holder unknown (/proc/locks unreadable)." if _still_locked(path) else ""
        if pid:
            try:
                return f" Held by {_describe_pid(pid)}."
            except (OSError, ValueError):
                return f" Held by pid {pid}."
        if not _still_locked(path):
            return ""  # released meanwhile: there is no holder to name
        if scans >= _HOLDER_SCANS_MAX or time.monotonic() >= deadline:
            return f" Holder unknown (not in /proc/locks after {scans} scans in {time.monotonic() - t0:.1f}s)."
        time.sleep(0.01)


def _ticket_note(path: Path, held_by: str = "") -> str:
    """` Holder: agent X, held 12s. N waiting in line.` from the holder's own note and the queue;
    the note's pid and command are added when the kernel (`held_by`) did not name the holder."""
    who = holder_text(path, full="Held by" not in held_by)
    return (f" Holder: {who}." if who else "") + queue_text(path)


def _who(path: Path) -> str:
    """The holder sentence(s) for a wait notice or a timeout: the kernel's, then the holder's own."""
    held_by = _holder_note(path)
    return held_by + _ticket_note(path, held_by)


def _still_locked(path: Path) -> bool:
    """Is the flock on `path` held by someone right now? (a non-blocking probe)"""
    try:
        with fsio.file_lock(path, 0, poll_s=0.01):
            return False
    except fsio.LockTimeout:
        return True
    except OSError:
        return True  # could not probe: keep the 'unknown' conclusion, not 'free'


def _locks_holder(want: str) -> int:
    """The pid holding the flock on `major:minor:inode` per one read of /proc/locks, or 0."""
    for line in Path("/proc/locks").read_text().splitlines():
        f = line.split()
        # `1: FLOCK ADVISORY WRITE 4242 fd:00:131077 0 EOF`.
        if any("->" in tok for tok in f[:2]):
            continue  # a blocked waiter (the kernel prefixes it), never the holder
        if len(f) >= _LOCK_FIELDS and f[1] == "FLOCK" and f[5] == want:
            pid = int(f[4])
            if pid > 0:
                return pid
    return 0


def _lock_id(path: Path) -> str:
    """`major:minor:inode` of ``path``, as /proc/locks names the file."""
    st = os.stat(path)
    return f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"


#: Rescans of /proc/locks when the holder is not in the first read, and the time they get.
_HOLDER_SCANS_MAX = 50
_HOLDER_SCAN_S = 1.0


#: Fields on a /proc/locks line up to and including the `major:minor:inode` column.
_LOCK_FIELDS = 6


#: How much of a holder's command line a lock-timeout message shows: its first
#: _CMD_SHOWN characters, as always, and past that its last _CMD_TAIL.
_CMD_SHOWN = 200
_CMD_TAIL = 60
#: An interpreter whose first argument is the script it runs: `python3`, `python3.13`, and
#: the build-suffixed `python3.13t` (free-threaded), `python3.13d`, `python3-dbg`.
_PYTHON = re.compile(r"python[0-9.]*[a-z]?(-dbg)?")


def _describe_pid(pid: int) -> str:
    """`pid N (command line)` -- the command from /proc, or just the pid.

    The interpreter (and a script it runs) is shown by its base name: a venv under a deep
    directory filled the whole budget with its path, cutting off the arguments that say
    WHAT holds the lock (bug B3a4bf051b4). A line still too long keeps its first
    _CMD_SHOWN characters and gains its tail, so nothing shown before is lost.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return f"pid {pid}"
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    if argv:
        argv[0] = os.path.basename(argv[0]) or argv[0]
    if len(argv) > 1 and _PYTHON.fullmatch(argv[0]) and argv[1].startswith("/"):
        argv[1] = os.path.basename(argv[1]) or argv[1]  # the script it runs, never an argument
    cmd = " ".join(argv).strip()
    if len(cmd) > _CMD_SHOWN + _CMD_TAIL + 3:
        cmd = f"{cmd[:_CMD_SHOWN]}...{cmd[-_CMD_TAIL:]}"
    return f"pid {pid} ({cmd})" if cmd else f"pid {pid}"


class AppendLockTimeout(TimeoutError):
    """Could not acquire the append lock within its bound: a clean, retryable refusal.

    A bare `TimeoutError` maps to `None` in `core.outcome.exit_for`, which the CLI reads
    as "a bug" and re-raises as a raw traceback. This subclass declares NOTHING ("could
    not run right now") so a command that cannot get the events lock prints the one
    informative line and exits 2 instead of a traceback (B-lock-timeout-raw-traceback).
    """

    exit_code = 2  # NOTHING (`core.outcome.exit_for`)
    #: The wait was cut by the call's own bound (`_busy.bounded_wait`) before the call wrote
    #: anything: the same call is safe to repeat, in ``retry_in_s`` seconds.
    busy = False
    retry_in_s = 0
    holder = ""


_JUST_RELEASED = "the lock was just released"
_UNNAMED = "the lock is held by a process this host cannot name"


def _unnamed(path: Path) -> str:
    """What to say when nothing names the holder (no /proc/locks, no note): released, or held."""
    return _UNNAMED if _locked_by_other(path) else _JUST_RELEASED


def _busy_timeout(path: Path, bound: Bound) -> AppendLockTimeout:
    """The short answer a bounded call gives: when to retry, who holds the lock, what it means."""
    waiting = queue_length(path)
    held_by = _holder_note(path).strip()
    note = holder_text(path, full="Held by" not in held_by)
    who = (held_by + (f" Holder: {note}." if note else "")).strip()  # the holder, not the line
    line = f" {waiting} waiting in line." if waiting else ""
    exc = AppendLockTimeout(
        f"busy: retry in {bound.retry_in_s(waiting)} s, "
        + (f"lock {who[:1].lower()}{who[1:]}" if who else f"{_unnamed(path)}.")
        + f"{line} Nothing was written: the same call is safe to repeat."
    )
    exc.busy, exc.retry_in_s = True, bound.retry_in_s(waiting)
    exc.holder = who.removeprefix("Held by ").removeprefix("Holder: ").removesuffix(".")
    return exc


#: The text of `_busy_timeout`, read back by `busy_meta`.
_BUSY_TEXT = re.compile(
    r"busy: retry in (\d+) s, (?:lock held by |lock holder: )?(.*?)\.?(?: \d+ waiting in line\.)?"
    r" Nothing was written: the same call is safe to repeat\.",
    re.S,
)


def busy_meta(text: str) -> dict[str, object]:
    """`busy`, `retry_in_s`, `holder` and the answer's own `text` from the output of another
    process (a fresh CLI run), which may wrap it in other lines; {} when it holds no such answer."""
    if (m := _BUSY_TEXT.search(text)) is None:
        return {}
    holder = "" if m[2] in (_JUST_RELEASED, _UNNAMED) else m[2]
    return {"busy": True, "retry_in_s": int(m[1]), "holder": holder, "text": m[0]}


@contextlib.contextmanager
def _flock(
    path: Path, timeout_s: float, notice_s: float = 5.0, *, bound: Bound | None = None
) -> Iterator[None]:
    """Exclusive advisory lock, with a bounded wait and a real error on timeout.

    The lock file is created once and NEVER atomically replaced: renaming over a lock
    file puts two holders on two different inodes, each believing it is exclusive. It is
    also never WRITTEN: its content is empty, so a project that commits it (before
    `.ddflow/.gitignore` exists) cannot get a merge conflict from it.

    A timeout says how long this process waited and, on Linux, who holds the lock (B184:
    a timeout under machine load was suspected and could not be told from a wedged agent).
    A wait that outlasts ``notice_s`` (``[log].lock_wait_notice_s``) says so on stderr, once,
    naming the holder, instead of leaving a silent pause (B-update-add-globs-slow).
    ``bound`` is the calling verb's (`_busy`): it can only shorten the wait, and a wait it cut
    before the call wrote anything fails as busy.
    """
    started = time.monotonic()
    if bound is not None:
        timeout_s = bound.cap(timeout_s)

    def say(waited: float) -> None:
        sys.stderr.write(
            f"ddflow: waiting for the events lock ({waited:.0f}s so far, gives up after "
            f"{timeout_s:.0f}s).{_who(path)}\n"
        )
        sys.stderr.flush()

    with contextlib.ExitStack() as held:
        try:  # only the acquisition: a timeout raised inside the block is not ours
            held.enter_context(
                fair_lock(path, timeout_s, poll_s=0.02, on_wait=say, notice_s=notice_s)
            )
        except fsio.LockTimeout:
            if bound is not None:
                bound.spend(time.monotonic() - started)
                if bound.busy:
                    raise _busy_timeout(path, bound) from None
            raise AppendLockTimeout(
                f"could not acquire {path} within {timeout_s}s "
                f"(waited {time.monotonic() - started:.1f}s, this is pid {os.getpid()})."
                f"{_who(path)} Another agent may be wedged, or the machine is "
                f"overloaded -- check `ddflow doctor`"
            ) from None
        if bound is not None:
            bound.spend(time.monotonic() - started)
        yield


#: How often `busy_if_stuck` looks again at a lock somebody holds.
_STUCK_POLL_S = 0.05


def busy_if_stuck(path: Path) -> None:
    """Raise the busy `AppendLockTimeout` when ONE holder keeps the lock for the whole of the
    running call's bound (`_busy.bounded_wait`); return at once when the lock is free, or as soon
    as it changes hands. Nothing to do outside a bound.

    Asked before a verb reads the log: on a large log that fold alone takes many seconds, and a
    call that will meet a stuck lock should say so without paying for it first. A lock that moves
    is no reason to refuse, however long its line: the verb takes its turn in it afterwards."""
    bound = current()
    if bound is None or not path.exists():
        return
    started = time.monotonic()

    def who_has_it() -> tuple[object, object] | None:
        # the holder's note (pid and when it took the lock), else the kernel's pid for it
        if note := holder(path):
            return (note.get("pid"), note.get("at"))
        with contextlib.suppress(OSError, ValueError):
            if pid := _locks_holder(_lock_id(path)):
                return (pid, None)
        return None

    first = who_has_it()
    # No name for the holder: nothing proves the lock stuck, so the verb's own wait decides.
    while first is not None and _locked_by_other(path):
        now = who_has_it()
        if now is None or now[0] != first[0] or (None not in (now[1], first[1]) and now != first):
            break  # another holder, or another hold of the same process
        # the note is written just after the lock is taken: a first look may have had the
        # kernel's pid alone, and the hold is pinned by its start once the note says it
        first = now if first[1] is None else first
        if time.monotonic() - started >= bound.left:
            bound.spend(time.monotonic() - started)
            raise _busy_timeout(path, bound)
        time.sleep(_STUCK_POLL_S)
    bound.spend(time.monotonic() - started)
