"""The lane registry: one small file per detached lane under ``.ddflow/local/lanes/``.

A lane started by ``spawn --run`` runs in a supervisor process that outlives its caller. Any later
process (``spawn status``, a recovery lane, the caps check of the next ``spawn --run``) finds the
lane through this file: its supervisor pid (and kernel start time, so a reused pid is told apart),
the lane's own pid, the endpoint slots it holds, its master, depth and budget, and the path of its
bounded events file. Local-machine state, git-ignored (``.ddflow/local``); the committed record of
a lane is the event log (``lane.ended``, ``session.note``), never this file.

Names only, never values: no key value is ever written here. Writes are atomic (a reader never sees
a torn file) and private (0600). Every read is bounded.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from ...core import naming
from ...infra import fsio
from .. import jobs as J

#: ``.ddflow/local/lanes``: also the parent of each lane's private home directory ``<lane>/``.
DIR = Path(".ddflow") / "local" / "lanes"
SUFFIX = ".json"
EVENTS_SUFFIX = ".events.jsonl"
#: ``<lane>.stop``: a stop asked for while the supervisor was still starting (it has no pid to
#: signal yet); the supervisor reads it once its signal handler is in place.
STOP_SUFFIX = ".stop"
#: ``<lane>.hang-<n>.txt``: the evidence of one hang at startup (`lanes.startup`).
HANG_INFIX = ".hang-"
#: Registry files read at most (a listing never walks an unbounded directory).
MAX_ENTRIES = 500
#: Most bytes of one registry file read (a bigger file is not ours: it reads as missing).
MAX_ENTRY_BYTES = 65_536
#: Room a resume leaves under the bound for the fields the supervisor fills in after admission.
ENTRY_HEADROOM = 1_024
#: A lane registered but whose supervisor pid is still unrecorded after this many seconds is dead
#: (the verb died between writing the file and starting the supervisor): it no longer counts.
STARTING_GRACE_S = 60.0
#: Most bytes of an events file read back.
MAX_EVENTS_READ = 1_000_000

STARTING, RUNNING, ENDED, FAILED = "starting", "running", "ended", "failed"
LIVE_STATES = (STARTING, RUNNING)


@dataclass
class Entry:
    lane: str
    repo: str
    item: str = ""
    template: str = ""
    digest: str = ""
    master: str = ""  #: who started it (the caller's agent id)
    holder: str = ""  #: the lane's own agent id: the lease holder and its ``DDFLOW_AGENT``
    depth: int = 1  #: 1 = started by a top-level caller; a worker's own spawns would be 2
    worktree: str = ""
    home: str = ""
    log: str = ""  #: the supervisor's output (the detached job's log file)
    budget_usd: float = 0.0
    route: str = ""
    pools: list[str] = field(default_factory=list)  #: endpoint slot pools the lane holds
    state: str = STARTING
    supervisor_pid: int = 0
    supervisor_start: str = ""  #: kernel start time of the supervisor (a reused pid differs)
    lane_pid: int = 0
    started_at: float = 0.0
    ended_at: float = 0.0
    detail: str = ""  #: why it failed, or how it ended (one line)
    session: str = ""  #: the agent session a resume re-invokes ("" = a fresh run)
    task: str = ""  #: the caller's ``--task``: ends a fresh prompt, is a resume's whole prompt
    harness: str = ""  #: the harness the lane started on (a resume must stay on it)
    resumes: int = 0  #: how many times this lane was resumed (spawn.max_resumes caps it)
    guard: str = ""  #: did the client run ddflow's guard: loaded | not loaded, "" = not known yet
    events_offset: int = 0  #: bytes of the events file earlier runs wrote (this run follows them)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FIELDS = {f.name for f in fields(Entry)}


def directory(repo: Path | str) -> Path:
    return Path(repo) / DIR


def path(repo: Path | str, lane: str) -> Path:
    return directory(repo) / f"{lane}{SUFFIX}"


def events_path(repo: Path | str, lane: str) -> Path:
    return directory(repo) / f"{lane}{EVENTS_SUFFIX}"


def stop_path(repo: Path | str, lane: str) -> Path:
    return directory(repo) / f"{lane}{STOP_SUFFIX}"


def request_stop(repo: Path | str, lane: str) -> bool:
    """Leave the stop marker for a supervisor that is still starting (False if it cannot be written)."""
    if not valid_name(lane):
        return False
    try:
        fsio.atomic_write(stop_path(repo, lane), "stop\n", mode=0o600)
    except OSError:
        return False
    return True


def stop_requested(repo: Path | str, lane: str) -> bool:
    return valid_name(lane) and stop_path(repo, lane).exists()


def clear_stop(repo: Path | str, lane: str) -> None:
    if valid_name(lane):
        stop_path(repo, lane).unlink(missing_ok=True)


def valid_name(lane: str) -> bool:
    """A lane id is a plain file stem: no separator, no dot-prefix."""
    return bool(lane) and "/" not in lane and "\\" not in lane and not lane.startswith(".")


def serialized_size(entry: Entry) -> int:
    """Bytes ``write`` persists: admission rejects an entry readers would refuse as oversized."""
    return len((json.dumps(entry.to_dict(), indent=1, sort_keys=True) + "\n").encode("utf-8"))


def task_fits(task: str) -> bool:
    """May a run's entry carry ``task``: half the entry, so its paths and later fields have room."""
    return len(json.dumps(task)) <= MAX_ENTRY_BYTES // 2


def write(entry: Entry, *, exclusive: bool = False) -> None:
    """Replace the lane's file (``exclusive``: refuse when it exists: FileExistsError)."""
    fsio.atomic_write(
        path(entry.repo, entry.lane),
        json.dumps(entry.to_dict(), indent=1, sort_keys=True) + "\n",
        mode=0o600,
        exclusive=exclusive,
    )


def read_checked(repo: Path | str, lane: str) -> tuple[Entry | None, bool]:
    """``(entry, present)`` from one initial open: absence is only an invalid name or a
    FileNotFoundError opening the file. An entry that opened but cannot be read, decoded or
    validated is present with no entry, even if it is removed before a later operation finishes."""
    if not valid_name(lane):
        return None, False
    try:
        f = path(repo, lane).open("rb")
    except (FileNotFoundError, ValueError):  # invalid paths cannot name an existing entry
        return None, False
    except OSError:
        return None, True
    with f:
        try:
            data = f.read(MAX_ENTRY_BYTES + 1)  # a hard bound on the read itself
        except OSError:
            return None, True
    if len(data) > MAX_ENTRY_BYTES:
        return None, True
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError is a ValueError
        return None, True
    if not isinstance(raw, dict) or raw.get("lane") != lane:
        return None, True
    got = {k: v for k, v in raw.items() if k in _FIELDS}
    base = Entry(lane=lane, repo="")
    for k, v in got.items():  # a wrong-typed field is a file that is not ours
        want = type(getattr(base, k))
        if not (isinstance(v, want) or (want is float and isinstance(v, int))) or isinstance(
            v, bool
        ) != (want is bool):
            return None, True
    try:
        return Entry(**got), True
    except TypeError:  # a present document missing a required field is unresolved, not absent
        return None, True


def read(repo: Path | str, lane: str) -> Entry | None:
    """The lane's entry, or None when there is no file or it cannot be read."""
    return read_checked(repo, lane)[0]


def _lane_names(repo: Path | str) -> list[str]:
    try:
        return [
            p.name[: -len(SUFFIX)]
            for p in directory(repo).iterdir()
            if p.name.endswith(SUFFIX) and not p.name.endswith(EVENTS_SUFFIX) and p.is_file()
        ]
    except FileNotFoundError:
        return []


def entries(repo: Path | str) -> list[Entry]:
    """Every lane's entry, oldest first (at most ``MAX_ENTRIES``)."""
    return entries_checked(repo)[0]


def entries_checked(repo: Path | str) -> tuple[list[Entry], bool]:
    """``(entries, whole)``: `entries`, and whether that is every lane there is. False when the
    directory or a file in it cannot be read, or the listing was cut: a lane may be missing."""
    try:
        names = sorted(_lane_names(repo))
    except OSError:
        return [], False
    got = [read_checked(repo, name) for name in names[:MAX_ENTRIES]]
    whole = len(names) <= MAX_ENTRIES and all(e is not None or not there for e, there in got)
    found = [e for e, _there in got if e is not None]
    return sorted(found, key=lambda e: (e.started_at, e.lane)), whole


def all_entries(repo: Path | str) -> list[Entry]:
    """Every lane's entry with no listing cap (pruning must see them all), oldest first. No lane
    directory is no lanes; a directory that cannot be read raises `OSError` (never "no lanes")."""
    got = [read(repo, name) for name in _lane_names(repo)]
    return sorted((e for e in got if e is not None), key=lambda e: (e.started_at, e.lane))


def reserve_name(
    repo: Path | str,
    lane: str,
    *,
    now: float,
    max_age_s: int,
    timeout_s: float,
    entry: Entry | None = None,
) -> None:
    """Serialize allocation between prepared plans and real supervised lanes in one checkout.

    Prepared plans only write private reservation files, so they never count as live workers.
    Expire unused reservations with the same age limit as plan briefs. A supervised launch's
    reservation is the registry entry itself.
    """
    plans = directory(repo) / "plans"
    marker = plans / lane
    with fsio.file_lock(directory(repo) / ".identity.lock", timeout_s):
        if plans.exists() and not plans.is_dir():
            raise NotADirectoryError(f"the launch reservation path is not a directory: {plans}")
        used = _active_plan_names(plans, now, max_age_s)
        used.update(map(naming.fold, _lane_names(repo)))
        if naming.fold(lane) in used or path(repo, lane).exists():
            raise FileExistsError(lane)
        if entry is None:
            fsio.atomic_write(marker, "", mode=0o600, exclusive=True)
        else:
            write(entry, exclusive=True)


def _active_plan_names(plans: Path, now: float, max_age_s: int) -> set[str]:
    if not plans.is_dir():
        return set()
    active = set()
    for p in plans.iterdir():
        try:
            if max_age_s > 0 and p.is_file() and now - p.stat().st_mtime > max_age_s:
                p.unlink()
                continue
        except OSError:
            pass
        active.add(naming.fold(p.name))
    return active


def identity_names(repo: Path | str) -> tuple[str, ...]:
    """All registry names, including lane stems whose entry could not be decoded."""
    lanes = _lane_names(repo)
    aliases = []
    for lane in lanes:
        if entry := read(repo, lane):
            aliases.extend(name for name in (entry.holder, entry.master) if name)
    return (*lanes, *aliases)


def prune(repo: Path | str, *, keep: int, now: float) -> list[str]:
    """Remove the files of all but the newest ``keep`` ENDED lanes (by end time): the entry,
    its log, its events file, its stop marker and its private home under the lane directory.
    A live lane (``live``) is never touched. A lane whose files could not all be removed keeps
    its entry (it stays listed, and the next prune tries again) and the sweep goes on with the
    next lane. Returns the lanes removed in full, oldest first."""
    ended = [e for e in all_entries(repo) if not live(e, now) and e.state not in LIVE_STATES]
    ended.sort(key=lambda e: (e.ended_at or e.started_at, e.lane))
    drop = ended[: max(0, len(ended) - max(0, keep))]
    d = directory(repo).resolve()
    return [e.lane for e in drop if _remove_lane(repo, e, d)]


def _remove_lane(repo: Path | str, e: Entry, d: Path) -> bool:
    """Remove one settled lane's files, its entry last and only when the rest is gone.

    Prune selected ``e`` before this call. Recheck it under resume's per-lane lock so a newly
    admitted lane and every file its supervisor will use survives this stale selection.
    """
    try:
        with fsio.file_lock(fsio.lock_path_for(path(repo, e.lane))):
            current = read(repo, e.lane)
            if current is not None and current.to_dict() != e.to_dict():
                return False
            for p in (
                events_path(repo, e.lane),
                stop_path(repo, e.lane),
                Path(e.log) if e.log else None,
                *directory(repo).glob(f"{e.lane}{HANG_INFIX}*"),
            ):
                if p is not None and _inside(p, d):
                    p.unlink(missing_ok=True)
            home = Path(e.home).resolve() if e.home else None
            if home is not None and _inside(home, d) and home.is_dir():
                fsio.rmtree_owned(home)
                if home.exists():
                    return False  # a file in it could not go: keep the entry, retry next time
            path(repo, e.lane).unlink(missing_ok=True)
    except (OSError, fsio.LockTimeout):
        return False
    return True


def _inside(p: Path, d: Path) -> bool:
    """``p`` lies inside the lane directory ``d`` (a registry field never points elsewhere)."""
    try:
        return p.resolve().is_relative_to(d) and p.resolve() != d
    except OSError:
        return False


def update(repo: Path | str, lane: str, **changes: Any) -> Entry | None:
    """Rewrite the lane's file with ``changes`` (None when it is gone)."""
    e = read(repo, lane)
    if e is None:
        return None
    for k, v in changes.items():
        if k in _FIELDS:
            setattr(e, k, v)
    write(e)
    return e


#: Raised by ``locked`` (and the registry's other locked steps) when the lock stays busy.
LockTimeout = fsio.LockTimeout


@contextlib.contextmanager
def locked(repo: Path | str, lane: str) -> Iterator[None]:
    """Hold the lane's own registry lock (the one ``update_if_current`` takes); ``fsio.LockTimeout``
    when it stays busy."""
    with fsio.file_lock(fsio.lock_path_for(path(repo, lane))):
        yield


def update_if_current(repo: Path | str, lane: str, expected: Entry, **changes: Any) -> Entry | None:
    """Apply ``changes`` only if the entry still equals ``expected``; one bounded, locked step.

    A competing state transition (or a lost lock race) returns None, so the caller starts nothing
    from its stale admission judgement.
    """
    try:
        with fsio.file_lock(fsio.lock_path_for(path(repo, lane))):
            current = read(repo, lane)
            if current is None or current.to_dict() != expected.to_dict():
                return None
            for k, v in changes.items():
                if k in _FIELDS:
                    setattr(current, k, v)
            write(current)
            return current
    except fsio.LockTimeout:
        return None


def supervisor_alive(e: Entry) -> bool:
    """The supervisor is the SAME process still running (a reused pid does not count)."""
    if not e.supervisor_pid or not J.alive(e.supervisor_pid):
        return False
    return not (
        e.supervisor_start and J.proc_start(e.supervisor_pid) not in ("", e.supervisor_start)
    )


def live(e: Entry, now: float = 0.0, grace_s: float = STARTING_GRACE_S) -> bool:
    """The lane counts against the caps: not ended and its supervisor is alive, or it was just
    registered and its supervisor has not been recorded yet (for at most ``grace_s`` after
    ``started_at``; ``now`` 0 means the grace has no end, as when no clock is at hand)."""
    if e.state not in LIVE_STATES:
        return False
    if e.supervisor_pid:
        return supervisor_alive(e)
    return not now or now - e.started_at <= grace_s


def settled(e: Entry) -> bool:
    """Its last run is over and recorded as over: what a resume, by a person or by an answer,
    asks for first. A lane still `running` whose supervisor died is neither live nor settled."""
    return e.state in (ENDED, FAILED)


@dataclass(frozen=True)
class Truth:
    """What the registry says about a lane NOW, from one judgement: ``spawn status`` and
    ``spawn resume`` both read it, so they cannot disagree about the same lane
    (LN-resume-state-truth). ``state`` is the entry's, or ``gone`` for a live state whose
    supervisor is no longer there; ``pid`` and ``age_s`` name the supervisor a refusal cites."""

    state: str
    live: bool
    pid: int
    age_s: float
    alive: bool = False  #: the one probe of the supervisor process this judgement made


def truth(e: Entry, now: float = 0.0) -> Truth:
    """One probe of the supervisor, one judgement: state, liveness and the probe itself agree."""
    alive = supervisor_alive(e) if e.supervisor_pid else False
    counts = e.state in LIVE_STATES and (
        alive if e.supervisor_pid else not now or now - e.started_at <= STARTING_GRACE_S
    )
    state = e.state
    if state in LIVE_STATES and not counts:
        state = "gone"  # the supervisor died without recording an end, or never started
    age = max(0.0, now - e.started_at) if now and e.started_at else 0.0
    return Truth(state, counts, e.supervisor_pid, age, alive)


def live_note(t: Truth) -> str:
    """The supervisor a `live` refusal cites: its pid and how long it has run."""
    if not t.live:
        return ""
    return f"supervisor pid {t.pid or 'not yet recorded'}, running for {t.age_s:.0f}s"


def append_event(repo: Path | str, lane: str, row: dict[str, Any], *, max_bytes: int) -> bool:
    """Append one canonical event row to the lane's events file; False once the file is
    ``max_bytes`` long (it is bounded: the log of the lane's end, not this file, is the record)."""
    p = events_path(repo, lane)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        if p.exists() and p.stat().st_size >= max_bytes:
            return False
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
        p.chmod(0o600)
    except OSError:
        return False
    return True


def events_size(repo: Path | str, lane: str) -> int:
    """Bytes the lane's events file holds now (0: no file, or it cannot be read)."""
    try:
        return events_path(repo, lane).stat().st_size
    except OSError:
        return 0


def read_events_checked(
    repo: Path | str, lane: str, start: int = 0
) -> tuple[list[dict[str, Any]], bool]:
    """(every event row of the lane's file from byte ``start``, whether the read was WHOLE): False when the file
    could not be read, is past ``MAX_EVENTS_READ`` (only its tail was read) or holds a row that is
    not one JSON object per line (a torn append). No file is an empty, whole read."""
    p = events_path(repo, lane)
    try:
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(start, size - MAX_EVENTS_READ))
            raw = f.read()
    except FileNotFoundError:
        return [], not start
    except OSError:
        return [], False
    whole = 0 <= size - start <= MAX_EVENTS_READ
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text, whole = raw.decode("utf-8", "replace"), False
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            whole = False
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            whole = False
    return rows, whole


def read_events(repo: Path | str, lane: str, limit: int = 50) -> list[dict[str, Any]]:
    """The last ``limit`` event rows the lane wrote."""
    try:
        with events_path(repo, lane).open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - MAX_EVENTS_READ))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows[-max(0, limit) :] if limit else []
