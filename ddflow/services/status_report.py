"""When the periodic status report is due, and what is kept about it (AE-status-report-job).

No daemon (D-sched-no-daemon-r2): the schedule tick asks `decide` at each call. The state is
one derived, git-ignored file, ``.ddflow/local/status-report.json``; losing it costs one
report early or late. Nothing here writes an event: the report is built from the log, and an
hourly event would grow the log for as long as anyone works.

Ports and adapters: a service, no new port. `infra.fsio` owns the file and the flock.
"""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Container, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import clock
from ..core.measuring import is_measuring
from ..core.model import State
from ..infra import fsio
from . import jobs as JOBS
from . import recovery as SR
from .approvals import view as V
from .digest import queue as DQ

STATE = "status-report.json"
LOCK = "status-report.lock"
#: How many ids of waits that are over are kept, so one that leaves and returns is not news.
#: The ids still waiting are all kept, however many.
REMEMBERED = 500
#: The id of the user's own section, which `delta` does not have.
CHECKLIST = "checklist"
#: What ends a report the brief had to cut: the commands that show the cut parts again.
CUT = "\n(cut; {})\n"


@dataclass(frozen=True)
class Due:
    #: "interval", "waiting" or "" (nothing to send now).
    due: str = ""
    #: Start the interval clock: this project has never had one.
    arm: bool = False


def _number(value: Any) -> float | None:
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    return float(value) if ok and math.isfinite(value) else None


def base_time(state: dict[str, Any]) -> float | None:
    """When the last report was made, else when the clock was started."""
    last = _number(state.get("last_at"))
    return last if last is not None else _number(state.get("armed_at"))


def decide(
    cfg: Config, state: dict[str, Any], now: float, *, working: bool, waiting: list[str]
) -> Due:
    knobs = cfg.status_report
    if not knobs.enabled:
        return Due()
    base = base_time(state)
    running = working or knobs.while_idle
    if running and base is not None and now - base >= knobs.interval_s:
        return Due("interval")
    if knobs.urgent and set(waiting) - set(state.get("waiting") or ()):
        return Due("waiting")
    return Due(arm=running and base is None)


def working(st: State, cfg: Config, now: float) -> bool:
    """Is a lane or a job running? A gate runs under its lane's lease."""
    if any(not st.items[iid].removed for iid in st.active_leases(now, cfg.lease.grace_s)):
        return True
    return any(not j.ended_at and JOBS.status(j).state == "running" for j in st.jobs.values())


def waiting_ids(st: State, cfg: Config, now: float, leave: Container[str] = ()) -> list[str]:
    """What waits on a person; ``leave``: askers whose asks are their own user's news."""
    rows = V.waiting_for_a_person(st, now)
    left = {r["id"] for r in rows if r["requested_by"] in leave}
    asks = [r["id"] for r in rows if r["id"] not in left]
    queue = [
        e.id for e in DQ.build(st, cfg, now).for_operator() if e.id.partition(":")[2] not in left
    ]
    return list(dict.fromkeys([*asks, *queue]))


def load(repo: Path) -> dict[str, Any]:
    """The kept state; {} when there is none or it is torn."""
    try:
        data = json.loads((SR.local_dir(repo) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(repo: Path, state: dict[str, Any]) -> None:
    d = SR.local_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    fsio.replace_text(d / STATE, json.dumps(state) + "\n", fsync=False)


@contextlib.contextmanager
def locked(repo: Path) -> Iterator[bool]:
    """One reporter at a time: False when another holds the report (never waits)."""
    with SR.pass_lock(repo, LOCK) as held:
        yield held


def sent(state: dict[str, Any], now: float, waiting: list[str]) -> dict[str, Any]:
    """``state`` after a report made at ``now`` that listed ``waiting``: the pending attempt
    is settled, so the next urgent report is not held back by it."""
    current = set(waiting)
    over = [i for i in state.get("waiting") or () if i not in current]
    kept = {k: v for k, v in state.items() if k != "tried_at"}
    return {**kept, "last_at": now, "waiting": [*over[-REMEMBERED:], *waiting]}


def unread_since(state: dict[str, Any]) -> float | None:
    """When the report nobody has read yet starts, so the next one covers it too."""
    unread = state.get("unread")
    if not isinstance(unread, dict) or unread.get("seen"):
        return None
    return _number(unread.get("since"))


def take_unread(repo: Path, agent: str) -> dict[str, Any]:
    """The undelivered report, once per agent; {} when there is none for this one."""
    unread = load(repo).get("unread")
    if not isinstance(unread, dict) or agent in (unread.get("seen") or ()):
        return {}
    with locked(repo) as held:
        if not held:
            return {}  # a report is being written: the next brief shows it
        state = load(repo)
        unread = state.get("unread")
        if not isinstance(unread, dict) or agent in (unread.get("seen") or ()):
            return {}
        unread["seen"] = [*(unread.get("seen") or ()), agent]
        save(repo, state)
    return unread


def _again(cfg: Config, since: float | None) -> str:
    """The commands that show what a cut report said: the log keeps the changes and the config
    the checklist, while the kept state may be replaced by the next report."""
    if since is None:
        return "all of it: ddflow status-report"
    text = f"changes: ddflow delta --since {clock.iso_at(since, timespec='seconds')}"
    names = [n.strip() for n in cfg.status_report.sections]
    wanted = ",".join(n for n in names if n and n != CHECKLIST)
    if wanted:
        text += f" --sections {wanted}"
    if cfg.status_report.checklist:
        text += "; checklist: ddflow config --filter status_report.checklist"
    return text


def brief_block(
    repo: Path, cfg: Config, agent: str, *, room: int = 0, dry_run: bool = False
) -> str:
    """The undelivered report for a brief, once per agent (the fallback delivery), cut to
    `[status_report].brief_chars` and to ``room`` characters (0: no such limit)."""
    knobs = cfg.status_report
    if dry_run or is_measuring() or not (knobs.enabled and knobs.in_brief):
        return ""
    try:
        unread = take_unread(repo, agent)
    except OSError:
        return ""  # a brief never fails on its extras
    text = str(unread.get("text") or "")
    limit = min((n for n in (knobs.brief_chars, room) if n > 0), default=0)
    if not text:
        return ""
    text += "\n"
    if limit and len(text) > limit:
        cut = CUT.format(_again(cfg, _number(unread.get("since"))))
        head = text[: max(limit - len(cut), 0)].rsplit("\n", 1)[0]
        text = head + cut if head else text[:limit]
    return text
