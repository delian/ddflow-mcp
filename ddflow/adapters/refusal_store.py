"""The `RefusalStore` port: the commands of an agent that ddflow refused, for its closing report.

They are kept on the machine, in `.ddflow/local/refusals.jsonl`, never in the event log: the log is
committed and pushed, and a refused command line can name a host or a path (operator 2026-12-29,
Q968ec1985e: "Local file"). Which adapter a project uses is asked in one place, `services.refusals`."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import fsio
from .clock import DEFAULT as CLOCK
from .ports import port

REL = Path(".ddflow") / "local" / "refusals.jsonl"
#: The file is halved once it is longer than this; a row is a few hundred bytes.
CAP_BYTES = 2_000_000
#: How long a writer waits for another one before it gives up on its row.
LOCK_WAIT_S = 1.0
#: "refused" by a rule (exit 3, a usage error, a blocked edit), or "failed": the call was not
#: accepted (exit 1 with no result, a missing argument or an unknown id).
#: "drafted": a bug that was only checked for duplicates, kept until one is filed.
REFUSED, FAILED, DRAFTED = "refused", "failed", "drafted"


@dataclass(frozen=True)
class Refusal:
    at: str  #: ISO time
    agent: str
    command: str  #: redacted by whoever adds it
    reason: str
    outcome: str = REFUSED


@dataclass(frozen=True)
class Kept:
    since: str  #: ISO time from which refusals were kept
    rows: Sequence[Refusal]
    dropped: int = 0  #: how many older ones a bound has cut, of any agent
    unread: int = 0  #: how many nobody can read: torn by a killed writer, or never written


@port
@runtime_checkable
class RefusalStore(Protocol):
    """Where refusals are kept. Default adapter: `LocalRefusals`; fake:
    `ddflow.adapters.fakes.refusal_store.FakeRefusalStore`."""

    def begin(self) -> None:
        """From now on refusals are kept, so that no rows means none. Best effort: never raises."""

    def add(self, refusal: Refusal) -> None:
        """Keep one more. Best effort: never raises."""

    def read(self) -> Kept | None:
        """What is kept, oldest first; None when nothing was ever kept here, which is not the same
        as no rows."""


def _now() -> str:
    return CLOCK.now_utc().isoformat().replace("+00:00", "Z")


class LocalRefusals:
    """The default adapter: one JSON line per row in `REL` of ``repo``. The file starts with the time
    since when it is kept. Past `CAP_BYTES` the older half goes, and the start moves to the oldest
    row that is left."""

    def __init__(self, repo: Path) -> None:
        self.path = Path(repo) / REL
        self._missed = self.path.with_suffix(".missed")

    def begin(self) -> None:
        with contextlib.suppress(OSError):  # there, but not readable now: it stays as it is
            if not self._headed():
                self._append([], _now())

    def add(self, refusal: Refusal) -> None:
        self._append([asdict(refusal)], refusal.at)

    def _headed(self) -> bool:
        """Whether the file has its first line: a writer killed at the start leaves less than that."""
        try:
            with self.path.open("rb") as f:
                return f.readline().endswith(b"\n")
        except FileNotFoundError:
            return False

    def _open_ended(self) -> bool:
        """Whether the last line was cut before its end: the next row must not be joined to it."""
        with self.path.open("rb") as f:
            f.seek(-1, 2)  # the last byte
            return f.read(1) != b"\n"

    def _append(self, rows: list[dict[str, str]], since: str) -> None:
        try:
            fsio.ensure_ignored_dir(self.path.parent)
            with fsio.file_lock(self.path.with_suffix(".lock"), LOCK_WAIT_S):
                new = not self._headed()
                start = "\n" if not new and self._open_ended() else ""
                torn = int(new and self.path.exists() and self.path.stat().st_size > 0)
                lines = [{"since": since, "unread": torn}, *rows] if new else rows
                with self.path.open("w" if new else "a", encoding="utf-8") as f:
                    f.write(start + "".join(json.dumps(x) + "\n" for x in lines))
                if self.path.stat().st_size > CAP_BYTES:
                    with contextlib.suppress(OSError):  # the row is kept, halved or not
                        self._halve()
        except (OSError, ValueError, TypeError):
            if rows:
                self._miss()

    def _miss(self) -> None:
        """Count a row that could not be written, one byte each: that needs no lock."""
        with contextlib.suppress(OSError), self._missed.open("ab") as f:
            if f.tell() < CAP_BYTES:
                f.write(b".")

    def _halve(self) -> None:
        kept = self._rows() or Kept(_now(), ())
        cut = len(kept.rows) // 2
        rows = list(kept.rows)[cut:]
        head = {
            "since": rows[0].at if rows else _now(),
            "dropped": kept.dropped + cut,
            "unread": kept.unread,
        }
        lines = [head, *map(asdict, rows)]
        fsio.replace_text(self.path, "".join(json.dumps(x) + "\n" for x in lines))

    def read(self) -> Kept | None:
        kept = self._rows()
        if kept is None or not self._missed.exists():
            return kept
        # one byte is one row (`_miss`), so the size is their number
        return replace(kept, unread=kept.unread + self._missed.stat().st_size)

    def _rows(self) -> Kept | None:
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        since, dropped, unread, rows = "", 0, 0, []
        for line in lines:
            try:
                raw = json.loads(line)
                if "since" in raw:
                    since, dropped = str(raw["since"]), int(raw.get("dropped") or 0)
                    unread += int(raw.get("unread") or 0)
                else:
                    known = {k: str(raw[k]) for k in Refusal.__annotations__ if k in raw}
                    rows.append(Refusal(**known))
            except (ValueError, TypeError, LookupError):
                unread += 1
        since = since or (rows[0].at if rows else "")
        return Kept(since, rows, dropped, unread) if since else None
