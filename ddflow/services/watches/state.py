"""When each watch was last read on this machine (P-schedule.watch): `.ddflow/local/watch.json`, git-ignored.

Reading is throttled per watch (`interval_s`, never under `[watch].min_interval_s`) so a tick every 30
seconds does not hammer a source. The throttle is local; WHAT was seen is `watch.observed` in the log.
A clock that went back never reads twice: a recorded time in the future waits."""

from __future__ import annotations

import json
from pathlib import Path

from ...infra import fsio

FILE = "watch.json"


def _path(repo: Path | str) -> Path:
    return Path(repo) / ".ddflow" / "local" / FILE


def checked(repo: Path | str) -> dict[str, float]:
    data = fsio.read_json(_path(repo))
    if isinstance(data, fsio.Unreadable) or not isinstance(data, dict):
        return {}
    return {
        k: float(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, int | float)
    }


def is_due(last: float | None, now: float, interval_s: float) -> bool:
    """Never read, or the interval has passed; a recorded time in the future (a clock set back) waits."""
    return last is None or now >= last + interval_s


def mark(repo: Path | str, ids: list[str], now: float) -> None:
    """Record ``now`` as the last read of each id. Never raises: a throttle that cannot be written is
    an extra read next time, not a failed tick."""
    try:
        rows = checked(repo)
        rows.update(dict.fromkeys(ids, now))
        fsio.ensure_ignored_dir(_path(repo).parent)
        fsio.atomic_write(_path(repo), json.dumps(rows, indent=1) + "\n")
    except OSError:
        return
