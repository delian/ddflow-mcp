"""The persisted observation store: what was seen of each client, across sessions (SU-announce).

`.ddflow/local/mcp-clients.json` (git-ignored, machine-local) holds one row per client KEY (the
name and version the client sent at `initialize`): the observed `state` (`honours`, `ignores` or
`probe-silent`), its `basis`, the ids of the sessions that were notified in silence, and the day
the row was last written. Nothing else is stored: no titles, no capabilities, no paths, no text
a client sent beyond its name and version, which are cut and stripped of control characters. A
session id is random and says nothing about the user.

It is what lets `Observations` count silent notifications in DIFFERENT sessions (shim processes):
`FileStore` is a `MutableMapping` that re-reads the file on every access and rewrites it
atomically (a temporary file next to it, then a rename), so two shims share what they learned and
a crash never leaves half a file. Bounded everywhere (r-bounded-everything): at most `max_rows`
rows (the oldest by day are dropped), a row not written for `max_age_days` days expires, a row
holds at most `MAX_SESSIONS` sessions, and a file over `max_bytes` is ignored, as is one that is
unreadable or of the wrong shape; the next write replaces it. Reading or writing never raises: a
store that cannot work is an empty one, and the client stays `unknown` (treated as hard).

Stdlib only. The day comes from `datetime.date`, as in `mcpshim.clients`; no clock of its own.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from .wire import log

FORM = 1
RELATIVE = Path(".ddflow") / "local" / "mcp-clients.json"
STATES = ("honours", "ignores", "probe-silent")
BASES = ("observed", "listen", "probe")
MAX_SESSIONS = 20
MAX_SESSION_LEN = 16
MAX_KEY_LEN = 200
MAX_BYTES = 256 * 1024
#: A writer waits for another's lock at most LOCK_TRIES * LOCK_WAIT_S seconds, then writes without it.
LOCK_TRIES = 50
LOCK_WAIT_S = 0.02
#: A lock directory whose mtime date is more than this many days back is a crashed writer's.
STALE_DAYS = 1


def path(repo: Path | str) -> Path:
    return Path(repo) / RELATIVE


def _clean_text(text: Any, limit: int) -> str:
    return "".join(c for c in str(text) if c.isprintable())[:limit] if isinstance(text, str) else ""


def _row(raw: Any, day: int | None = None) -> dict[str, Any] | None:
    """`raw` as a stored row (only the known fields, bounded), or None when it is not one."""
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    if state is not None and state not in STATES:
        return None
    basis = raw.get("basis")
    sessions = raw.get("sessions")
    when = day if day is not None else raw.get("day")
    if isinstance(when, bool) or not isinstance(when, int):
        return None
    out: dict[str, Any] = {
        "state": state,
        "basis": basis if basis in BASES else None,
        "sessions": [
            _clean_text(s, MAX_SESSION_LEN)
            for s in (sessions if isinstance(sessions, list) else [])[-MAX_SESSIONS:]
            if isinstance(s, str) and s
        ],
        "day": when,
    }
    return out


class FileStore(MutableMapping):  # type: ignore[type-arg]
    def __init__(
        self,
        file: Path | str,
        *,
        max_rows: int = 64,
        max_age_days: int = 90,
        max_bytes: int = MAX_BYTES,
        today: Callable[[], int] | None = None,
    ):
        self.file = Path(file)
        self.max_rows = max(1, int(max_rows))
        self.max_age = max(1, int(max_age_days))
        self.max_bytes = max(1, int(max_bytes))
        self.today = today or (lambda: date.today().toordinal())

    # -- the file ------------------------------------------------------------------------------

    def load(self) -> dict[str, dict[str, Any]]:
        """The rows in the file that are usable and not expired; {} for anything else."""
        try:
            if self.file.stat().st_size > self.max_bytes:
                log("the client store is over its size cap and is ignored")
                return {}
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        rows = data.get("rows") if isinstance(data, dict) and data.get("form") == FORM else None
        if not isinstance(rows, dict):
            return {}
        floor = self.today() - self.max_age
        out: dict[str, dict[str, Any]] = {}
        for key, raw in rows.items():
            row = _row(raw)
            if (
                isinstance(key, str)
                and key
                and len(key) <= MAX_KEY_LEN
                and row
                and row["day"] >= floor
            ):
                out[key] = row
        return out

    def save(self, rows: dict[str, dict[str, Any]]) -> None:
        while len(rows) > self.max_rows:  # drop the oldest by day (insertion order breaks a tie)
            rows.pop(min(rows, key=lambda k: rows[k]["day"]))
        text = json.dumps({"form": FORM, "rows": rows}, sort_keys=True, separators=(",", ":"))
        tmp = self.file.with_name(f"{self.file.name}.{secrets.token_hex(4)}.tmp")
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as out:
                out.write(text + "\n")
            tmp.replace(self.file)
        except OSError as exc:
            log(f"could not save the client store ({type(exc).__name__})")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log("could not remove a temporary client store file")

    def _stale(self, lock: Path) -> bool:
        """Was the lock last touched on a calendar day before yesterday (so at least a day old, up to two)? A live writer holds it for milliseconds."""
        try:
            return date.fromtimestamp(lock.stat().st_mtime).toordinal() < self.today() - STALE_DAYS
        except (OSError, ValueError, OverflowError):
            return False

    @contextmanager
    def locked(self) -> Iterator[None]:
        """One writer at a time across processes: a lock DIRECTORY next to the file (`mkdir` is
        atomic). A writer that cannot get it within a bounded wait writes WITHOUT it and never
        touches the holder's lock (a live holder is not robbed of its exclusion; the worst case is
        one lost update, never a hang); a lock untouched for a day is a crashed writer's and is
        cleared.
        """
        lock = self.file.with_name(self.file.name + ".lock")
        held = False
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            for _ in range(LOCK_TRIES):
                try:
                    lock.mkdir()
                    held = True
                    break
                except FileExistsError:
                    threading.Event().wait(LOCK_WAIT_S)
            else:  # too long: write without the lock, never touching the holder's
                log("the client store lock is busy; writing without it")
                if self._stale(lock):
                    try:
                        lock.rmdir()  # a holder that crashed days ago
                        lock.mkdir()
                        held = True
                    except OSError:
                        log("could not clear a stale client store lock")
        except OSError as exc:
            log(f"could not lock the client store ({type(exc).__name__})")
        try:
            yield
        finally:
            if held:  # only ever remove a lock this writer holds
                try:
                    lock.rmdir()
                except OSError:
                    log("could not release the client store lock")

    def mutate(self, key: str, change: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        """Read-modify-write of one row under the lock: `change(current row or {})` returns the
        new row, or None to leave it. What `Observations` uses, so no session's silence is lost."""
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN:
            return
        with self.locked():
            rows = self.load()
            new = _row(change(dict(rows.get(key) or {})), self.today())
            if new is not None:
                rows.pop(key, None)
                rows[key] = new
                self.save(rows)

    # -- the mapping ---------------------------------------------------------------------------

    def __getitem__(self, key: str) -> dict[str, Any]:
        return self.load()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        row = _row(value, self.today())
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN or row is None:
            return
        self.mutate(key, lambda _cur: row)

    def __delitem__(self, key: str) -> None:
        with self.locked():
            rows = self.load()
            if rows.pop(key, None) is not None:
                self.save(rows)

    def __iter__(self) -> Iterator[str]:
        return iter(self.load())

    def __len__(self) -> int:
        return len(self.load())


def key_of(info: Any) -> str:
    """The store key of a client: its name and version, cut and printable ('' when it has no
    name)."""
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        return ""
    name = _clean_text(info["name"].strip().lower(), 80)
    return json.dumps([name, _clean_text(info.get("version"), 64)]) if name else ""
