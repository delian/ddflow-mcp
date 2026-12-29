"""The commands of an agent that ddflow refused: what one record of them is, and the ONE place that
keeps them (RP-closing-report-from-records).

They are kept in a file of this machine, `.ddflow/local/refusals.jsonl`, never in the event log: the
log is committed and pushed, and a refused command line can name a host or a path (operator
2026-12-29, Q968ec1985e: "Local file"). So another clone does not have them, and whatever goes into
the log (the kept final report) names their number only. `store` is the one line to change for
another place: a `Store` that is returned here is written to and read by everyone.

A row is one JSON line, redacted before it is written. The file starts with the time since when it is
kept, so a reader can tell "none" from "not recorded then". It is bounded: past `CAP_BYTES` the older
half goes, and the start moves to the oldest row that is left. ``add`` never raises.

Ports and adapters: `Store` is the port, `LocalFile` its adapter over `infra.fsio`."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from ..core.clock import now_iso
from ..infra import fsio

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


class Store(Protocol):
    """Where refusals are kept. ``add`` is best effort: it never raises. ``read`` gives them oldest
    first, None when none were ever kept here, which is not the same as no rows. ``begin`` says that
    from now on they are kept, so that no rows means none."""

    def begin(self) -> None: ...

    def add(self, refusal: Refusal) -> None: ...

    def read(self) -> Kept | None: ...


class LocalFile(Store):
    def __init__(self, repo: Path) -> None:
        self.path = Path(repo) / REL

    def begin(self) -> None:
        if not self.path.exists():
            self._append([], now_iso())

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
        kept = self.read()
        rows = list(kept.rows)[len(kept.rows) // 2 :] if kept else []
        head = {"since": rows[0].at if rows else now_iso()}
        lines = [head, *map(asdict, rows)]
        fsio.replace_text(self.path, "".join(json.dumps(x) + "\n" for x in lines))

    def read(self) -> Kept | None:
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        since, rows = "", []
        for line in lines:
            try:
                raw = json.loads(line)
                if "since" in raw:
                    since = str(raw["since"])
                else:
                    rows.append(
                        Refusal(**{k: str(raw[k]) for k in Refusal.__annotations__ if k in raw})
                    )
            except (ValueError, TypeError, LookupError):
                continue  # a torn line of a killed writer
        return Kept(since or (rows[0].at if rows else now_iso()), rows)


def store(repo: Path, cfg: Any) -> Store:
    """The store of ``repo``: the one line to change for another place."""
    del cfg
    return LocalFile(repo)
