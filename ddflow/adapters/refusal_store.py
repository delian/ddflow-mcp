"""The `RefusalStore` port: the commands of an agent that ddflow refused, for its closing report.

They are kept on the machine, in `.ddflow/local/refusals.jsonl`, never in the event log: the log is
committed and pushed, and a refused command line can name a host or a path (operator 2026-12-29,
Q968ec1985e: "Local file"). Which adapter a project uses is asked in one place, `services.refusals`."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import fsio
from .clock import DEFAULT as CLOCK
from .ports import port

REL = Path(".ddflow") / "local" / "refusals.jsonl"
#: The file is halved once it is longer than this; a row is a few hundred bytes.
CAP_BYTES = 2_000_000
#: "refused" by a rule (exit 3, a usage error, a blocked edit), or "failed": the call was not
#: accepted (exit 1 with no result, a missing argument or an unknown id).
REFUSED, FAILED = "refused", "failed"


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

    def begin(self) -> None:
        if not self.path.exists():
            self._append([], _now())

    def add(self, refusal: Refusal) -> None:
        self._append([asdict(refusal)], refusal.at)

    def _append(self, rows: list[dict[str, str]], since: str) -> None:
        try:
            fsio.ensure_ignored_dir(self.path.parent)
            with fsio.file_lock(self.path.with_suffix(".lock"), 1.0):
                new = not self.path.exists()
                with self.path.open("a", encoding="utf-8") as f:
                    for row in [{"since": since}, *rows] if new else rows:
                        f.write(json.dumps(row) + "\n")
                if self.path.stat().st_size > CAP_BYTES:
                    self._halve()
        except (OSError, ValueError, TypeError):
            return

    def _halve(self) -> None:
        kept = self.read() or Kept(_now(), ())
        cut = len(kept.rows) // 2
        rows = list(kept.rows)[cut:]
        head = {"since": rows[0].at if rows else _now(), "dropped": kept.dropped + cut}
        lines = [head, *map(asdict, rows)]
        fsio.replace_text(self.path, "".join(json.dumps(x) + "\n" for x in lines))

    def read(self) -> Kept | None:
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        since, dropped, rows = "", 0, []
        for line in lines:
            try:
                raw = json.loads(line)
                if "since" in raw:
                    since, dropped = str(raw["since"]), int(raw.get("dropped") or 0)
                else:
                    known = {k: str(raw[k]) for k in Refusal.__annotations__ if k in raw}
                    rows.append(Refusal(**known))
            except (ValueError, TypeError, LookupError):
                continue  # a torn line of a killed writer
        return Kept(since or (rows[0].at if rows else _now()), rows, dropped)
