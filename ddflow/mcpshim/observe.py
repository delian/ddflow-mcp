"""What the shims of this project learned of their clients, for a person (SU-observe-client-capability).

`announce.Observations` learns whether a client lists its tools again when it is told that they
changed, and `clientstore` keeps that per client name and version. This module reads those rows
for `ddflow harness show` (what was seen of one agent) and `ddflow doctor` (a client that stayed
silent although its table row vouches for it: the row may be out of date).

It only reads, and an unreadable store is an empty one. The shim does not load it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import clients as C
from . import clientstore as CS

#: Versions named per agent, and contradictions told; the rest is a count.
SHOWN = 3
_HOW = {"listen": "it subscribed to the change", "observed": "it listed its tools again"}


@dataclass(frozen=True)
class Seen:
    name: str
    version: str
    state: str | None
    basis: str | None
    day: int
    silent: int  # sessions that were told and did not list again

    def words(self) -> str:
        when = date.fromordinal(self.day).isoformat()
        what = f"{self.version or 'no version'}, {when}"
        if self.state == C.HONOURS:
            since = f", since then silent in {self.silent} session(s)" if self.silent else ""
            return f"honours ({what}: {_HOW.get(self.basis or '', 'observed')}{since})"
        silence = f"{what}: silent in {self.silent} session(s)"
        return f"{self.state if self.state == C.IGNORES else 'undecided'} ({silence})"


def read(repo: Path | str, *, max_rows: int, max_age_days: int) -> list[Seen]:
    """The clients something was seen of, the newest first; none with the store off (0 rows)."""
    if max_rows <= 0:
        return []
    out = []
    for key, row in CS.FileStore(CS.path(repo), max_age_days=max_age_days).load().items():
        try:
            who = json.loads(key)
            date.fromordinal(row["day"])
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue  # not a key or a day that the shim writes
        if not (isinstance(who, list) and [type(w) for w in who] == [str, str]):
            continue
        name, version = who
        if row["state"] in (C.HONOURS, C.IGNORES) or row["sessions"]:
            silent = len(row["sessions"])
            out.append(Seen(name, version, row["state"], row["basis"], row["day"], silent))
    return sorted(out, key=lambda s: -s.day)


def line(harness_id: str, rows: Iterable[Seen]) -> str:
    """What was seen of the agent `harness_id`, in one line; "" when nothing was."""
    mine = [s.words() for s in rows if C.harness_of(s.name) == harness_id]
    more = f"; +{len(mine) - SHOWN} more" if len(mine) > SHOWN else ""
    return "; ".join(mine[:SHOWN]) + more


def contradictions(rows: Iterable[Seen], need: int) -> list[Seen]:
    """The clients whose table row says that they list again (`clients.vouched`) and that did not,
    in `need` different sessions. The row still stands: silence may have another cause.
    (Only the sessions since it last listed again count.)"""
    return [
        s for s in rows if s.silent >= need and C.vouched({"name": s.name, "version": s.version})
    ]
