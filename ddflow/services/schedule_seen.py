"""When a job in a file was first seen, and what a one-shot's record says when it started late.

A job in `.ddflow/schedules` has no creation time in the log. The first tick that sees it, or sees it
with other triggers, records one `schedule.seen` event: the time, the due instant of each `in` trigger
and, as the event's agent, whose tick it was (operator, Qdad5ac946a). Nothing scheduled before that
instant runs; `services.jobdue` counts from it.
"""

from __future__ import annotations

from collections.abc import Callable

from ..core import clock
from ..core import jobdue as JD
from ..core import schedule_fire as SF
from ..core.model import Schedule, State
from ..infra.log import EventLog
from . import schedule as SV
from . import schedule_spec as SP
from .logview import log_view

#: The state of a report row for a sighting: recorded, nothing fired.
FIRST_SEEN = "first-seen"
#: A one-shot that starts at least this many seconds after its instant says so in its record.
LATE_SAID_S = 60.0


def unseen(st: State, defs: SV.Definitions) -> list[SV.Defined]:
    """The enabled jobs of a file with a time trigger that no tick has recorded seeing."""
    return [
        d
        for d in defs.jobs.values()
        if d.source not in (SV.SOURCE_LOG, SV.SOURCE_CADENCE)
        and d.job.enabled
        and SP.triggers_of(d.job)
        and SP.trigger_digest(d.job) not in st.schedule_seen.get(d.job.id, {})
    ]


def record(
    log: EventLog,
    st: State,
    defs: SV.Definitions,
    now: float,
    *,
    dry_run: bool,
    read: Callable[[EventLog], State | None],
) -> list[tuple[str, str]]:
    """Record each first sighting and note it in ``st``; the (job, why) pairs written here. Decided
    under the append lock on the state ``read`` returns, so two sessions write one. A dry run
    writes nothing."""
    out: list[tuple[str, str]] = []
    for d in [] if dry_run else unseen(st, defs):
        jid, digest = d.job.id, SP.trigger_digest(d.job)
        held: dict = {}

        def new(jid: str = jid, digest: str = digest, held: dict = held) -> bool:
            fresh = read(log)
            if fresh is None:
                return False
            held.update(fresh.schedule_seen.get(jid, {}).get(digest, {}))
            return not held

        entry = {"now": now, "due": SP.due_of(d.job, now)}
        with log_view(), log.decide_then_append(new) as first:
            if first:
                log.append("schedule.seen", jid, {**entry, "digest": digest})
                out.append((jid, f"defined by {d.source}"))
        st.schedule_seen.setdefault(jid, {})[digest] = held or entry
    return out


def unrun(st: State, v: JD.Verdict) -> bool:
    """A one-shot that expired before anything ran it, and that no record says so yet."""
    held = SF.claimed_keys(st.schedule_fires.get(v.job, ()))
    return v.state == "expired" and bool(v.run_key) and v.run_key not in held


def lateness(job: Schedule, v: JD.Verdict) -> str:
    """What the record of a one-shot that started late begins with; empty when it was on time."""
    if v.late_s < LATE_SAID_S or not SP.is_one_shot(job):
        return ""
    return f"late by {clock.fmt_age(v.late_s, 'h', places=1)}: "
