"""Schedule doctor and observability (SJ-doctor).

What is wrong with the scheduled jobs, what each job last did and when it runs next. Everything
here is a pure function of the folded state, the definitions and a `now` the caller reads from the
Clock port: no clock, no file write, no event. `ddflow doctor` (one bounded section), the `schedule
list|show` rows and the tick's alert stage all read it, so they cannot disagree.

A finding carries an OWNER, a NEXT CALL and a DEDUPE KEY (r-alert-owner-next-call): who is to act,
the exact command that looks into it, and a key that is the same for the same fault every time, so a
sink never delivers one fault twice.

    overdue    a due occurrence is later than its grace: the tick has not run it (note)
    stuck      a claim with no outcome past its ttl: its run never finished; the next tick records it
               `interrupted` (problem)
    interrupted the newest fire of a job died unfinished (note)
    orphan     a claim or fire of a job that is no longer defined (note)
    clock      the wall clock reads behind the newest recorded fire: the tick fires nothing (problem)
    paused     a job auto-paused after N failed fires, with the last reason (problem)
    paused-until a job a person or agent paused until an instant (`schedule pause --until`) (note)
    breaker    an event trigger whose circuit breaker is open (note)
    os-timer   one-shot jobs wait for a tick and no OS timer is installed: UNAVAILABLE, never ok (note)
    watch-silent a watch could not be read `[watch].silent_after_reads` times in a row (note)
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import clock
from ..core import schedule_fire as SF
from ..core.model import State
from ..core.schedule_fields import _is_one_shot
from . import jobdue as JDS
from . import schedule as SV
from . import schedule_provenance as PV
from . import schedule_tick as ST
from . import triggers as TR
from . import watches as SW
from .logview import view_events
from .wake import sinks

PROBLEM, NOTE = "problem", "note"
#: The wake subscription key an agent lists in `[wake].subscriptions` to be told of a finding.
WAKE_KEY = "schedule_alert"
#: Who acts when a job names no owner.
DEFAULT_OWNER = "operator"
#: How long a reason line may run in a report row.
REASON_CHARS = 160


@dataclass(frozen=True)
class Finding:
    code: str
    job: str
    severity: str
    detail: str
    owner: str
    next_call: str
    key: str

    def line(self) -> str:
        return (
            f"schedule {self.job}: {self.code}: {self.detail} "
            f"[owner {self.owner}; next: `{self.next_call}`; key {self.key}]"
        )


def _short(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= REASON_CHARS else text[: REASON_CHARS - 1] + "…"


def os_timer_state() -> tuple[str, str]:
    """``(state, why)`` of the OS timer that would call the tick without a ddflow command: always
    `unavailable` until CTL-os-timers exists. Never `ok` by default (r-evidence-over-assertion)."""
    return (
        "unavailable",
        "no OS timer support yet (CTL-os-timers): `ddflow schedule tick` from cron or systemd is the manual way",
    )


def _owner(defs: SV.Definitions, job: str, fallback: str = "") -> str:
    d = defs.jobs.get(job)
    return (d.job.owner if d is not None and d.job.owner else "") or fallback or DEFAULT_OWNER


def _job_findings(cfg: Config, st: State, defs: SV.Definitions, now: float) -> Iterable[Finding]:
    verdicts = {v.job: v for v in JDS.evaluate(cfg, st, defs, now)}
    for jid in sorted(defs.jobs):
        d = defs.jobs[jid]
        if not ST.fireable(d):
            continue
        owner = _owner(defs, jid)
        entries = st.schedule_fires.get(jid, [])
        streak, why = SF.paused(entries, ST.digest_of(d.job), cfg.scheduler.pause_after_failures)
        if streak:
            yield Finding(
                "paused",
                jid,
                PROBLEM,
                f"auto-paused after {streak} failed fire(s) in a row, last: {_short(why) or 'no reason recorded'}",
                owner,
                f"ddflow schedule show {jid}",
                f"schedule:paused:{jid}:{ST.digest_of(d.job)}",
            )
        v = verdicts.get(jid)
        if v is not None and v.state in ("due", "skipped") and v.late_s > _grace_s(d):
            yield Finding(
                "overdue",
                jid,
                NOTE,
                f"{v.late_s / 3600:.1f}h late ({v.state}); nothing has run it",
                owner,
                "ddflow schedule tick",
                f"schedule:overdue:{v.run_key}",
            )
        if entries and entries[-1].get("state") == SF.INTERRUPTED:
            e = entries[-1]
            yield Finding(
                "interrupted",
                jid,
                NOTE,
                f"its newest fire {e.get('key')} was interrupted: {_short(e.get('reason', ''))}",
                owner,
                f"ddflow schedule show {jid}",
                f"schedule:interrupted:{e.get('key')}",
            )


def _pause_findings(defs: SV.Definitions, now: float) -> Iterable[Finding]:
    """A job held by `schedule pause --until` while the instant is ahead: a note, keyed on the instant."""
    for jid, d in sorted(defs.jobs.items()):
        if held := ST.paused_until(d.job, now):
            yield Finding(
                "paused-until",
                jid,
                NOTE,
                f"paused until {held} by a{'n agent' if d.job.paused_by == 'agent' else ' person'}: "
                "its occurrences until then are recorded skipped, and it resumes by itself",
                _owner(defs, jid),
                f"ddflow schedule enable {jid}",
                f"schedule:paused-until:{jid}:{held}",
            )


def _grace_s(d: SV.Defined) -> float:
    """How late an occurrence may be before it is overdue: the job's own grace."""
    return float(SV.effective_grace_s(d.job))


def _claim_findings(st: State, defs: SV.Definitions, now: float) -> Iterable[Finding]:
    for job, e in SF.stale_claims(st.schedule_fires, now):
        stuck = (
            f"claim {e['key']} by {e.get('by', '?')} via {e.get('via', '?')} has had no outcome since "
            f"{clock.iso_at(float(e.get('claimed_now', 0.0)))} (ttl {int(e.get('ttl_s', 0))}s): its run never "
            "finished; the next tick records it interrupted"
        )
        yield Finding(
            "stuck",
            job,
            PROBLEM,
            stuck,
            _owner(defs, job, str(e.get("by", ""))),
            "ddflow schedule tick",
            f"schedule:stuck:{e['key']}",
        )
    for job in sorted(st.schedule_fires):
        d = defs.jobs.get(job)
        if (d is None or not d.job.enabled) and SF.unfinished(st.schedule_fires[job]):
            yield Finding(
                "orphan",
                job,
                NOTE,
                "a claim is open for a job that is "
                + ("not defined any more" if d is None else "disabled"),
                DEFAULT_OWNER,
                f"ddflow schedule show {job}",
                f"schedule:orphan:{job}",
            )


def _clock_findings(cfg: Config, st: State, now: float) -> Iterable[Finding]:
    behind = SF.clock_behind_s(st.schedule_fires, now, cfg.scheduler.clock_skew_s)
    if behind:
        yield Finding(
            "clock",
            "*",
            PROBLEM,
            f"the clock reads {behind:.0f}s behind the newest recorded fire; the tick fires nothing until it catches up",
            DEFAULT_OWNER,
            "ddflow schedule tick --dry-run",
            "schedule:clock",
        )


def _breaker_findings(repo: Path, st: State, defs: SV.Definitions) -> Iterable[Finding]:
    trigs, _errors = TR.load(repo, {i: d.job for i, d in defs.jobs.items()})
    for tid, trig in sorted(trigs.items()):
        held = TR._held(st, trig)
        if held >= trig.breaker:
            yield Finding(
                "breaker",
                tid,
                NOTE,
                f"the circuit breaker is open: {held} remediation(s) in a row failed or yielded nothing",
                DEFAULT_OWNER,
                f"ddflow schedule trigger show {tid}",
                f"schedule:breaker:{tid}:{trig.digest()}",
            )


def _timer_findings(defs: SV.Definitions) -> Iterable[Finding]:
    state, why = os_timer_state()
    waiting = sorted(i for i, d in defs.jobs.items() if ST.fireable(d) and _is_one_shot(d.job))
    if state != "ok" and waiting:
        yield Finding(
            "os-timer",
            ",".join(waiting),
            NOTE,
            f"one-shot job(s) wait for the next ddflow call and no OS timer is installed ({state}: {why})",
            DEFAULT_OWNER,
            "ddflow schedule tick",
            "schedule:os-timer",
        )


def _watch_findings(repo: Path, cfg: Config, st: State) -> Iterable[Finding]:
    """A watch whose last `silent_after_reads` reads (or more) could not be made. The key names the time
    its value was last RECORDED (`watch.observed` ok: a baseline, a change, or the recovery that ends a
    streak; an ordinary unchanged read writes nothing), so one silence is one fault however long it
    lasts, and a new silence after a recovery is a new one."""
    n = int(cfg.watch.silent_after_reads)
    if n <= 0 or not st.watch_state:
        return
    defined, _errors = SW.load(repo)
    for wid, row in sorted(st.watch_state.items()):
        failures = int(row.get("failures", 0))
        if failures < n or wid not in defined:
            continue
        since = row.get("now") or 0.0
        recorded = clock.iso_at(float(since)) if since else "never"
        yield Finding(
            "watch-silent",
            wid,
            NOTE,
            f"silent for {failures} read(s) in a row (value last recorded {recorded}): "
            f"{_short(row.get('reason', '') or 'no reason recorded')}",
            DEFAULT_OWNER,
            f"ddflow schedule watch check {wid}",
            f"schedule:watch-silent:{wid}:{since}",
        )


def findings(repo: Path, cfg: Config, st: State, now: float) -> list[Finding]:
    """Every finding about the scheduled jobs at ``now``, in a stable order. Empty, at once, for a
    project with no job that has an action, no fire record and no trigger."""
    defs = SV.definitions(repo, cfg, st)
    silent = list(_watch_findings(repo, cfg, st))
    if not (ST.has_fireable(defs) or st.schedule_fires or (repo / TR.TRIGGERS_DIR).is_dir()):
        return silent
    out = [
        *silent,
        *_claim_findings(st, defs, now),
        *_job_findings(cfg, st, defs, now),
        *_clock_findings(cfg, st, now),
        *_breaker_findings(repo, st, defs),
        *_timer_findings(defs),
        *_pause_findings(defs, now),
    ]
    return sorted(out, key=lambda f: (f.severity != PROBLEM, f.code, f.job, f.key))


def doctor_findings(repo: Path, cfg: Config, st: State, now: float) -> tuple[list[str], list[str]]:
    """``(problems, notes)`` for `ddflow doctor`: one line per finding. Never raises: a section that
    cannot be built is one note, not a doctor that fails."""
    try:
        found = findings(repo, cfg, st, now)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [], [
            f"schedule: the scheduler section could not be built ({type(exc).__name__}: {exc})"
        ]
    return (
        [f.line() for f in found if f.severity == PROBLEM],
        [f.line() for f in found if f.severity != PROBLEM],
    )


# -- last run, next run, history, late-by (`schedule list|show`) --------------------------------------------


def observe(cfg: Config, st: State, defs: SV.Definitions, now: float) -> dict[str, dict[str, Any]]:
    """Per job: its state now, who created and last changed it, last run, next run, how late the due occurrence is, the failure
    streak and the paused flag, and the history (the fire records the fold keeps, newest last).
    Reads only; appends nothing."""
    verdicts = {v.job: v for v in JDS.evaluate(cfg, st, defs, now)}
    out: dict[str, dict[str, Any]] = {}
    for jid, d in defs.jobs.items():
        v = verdicts.get(jid)
        entries = st.schedule_fires.get(jid, [])
        ran = st.cadences.get(jid, [])
        streak, why = SF.failure_streak(entries, ST.digest_of(d.job))
        limit = cfg.scheduler.pause_after_failures
        out[jid] = {
            "state": v.state if v else "",
            **PV.origin(st, d),
            "last_run": ran[-1].get("at", "") if ran else "",
            "last_run_by": ran[-1].get("by", "") if ran else "",
            "last_fire": _history_row(entries[-1], now) if entries else {},
            "next_run": clock.iso_at(v.next_at if v.next_at is not None else v.runs_at)
            if v is not None and (v.next_at is not None or v.runs_at is not None)
            else "",
            "late_by_s": round(v.late_s, 1)
            if v is not None and v.state in ("due", "skipped")
            else 0.0,
            "failures_in_a_row": streak,
            "paused": bool(limit and streak >= limit),
            "paused_until": ST.paused_until(d.job, now),
            "last_failure": _short(why),
            "history": [_history_row(e, now) for e in entries],
        }
    return out


def _history_row(e: dict[str, Any], now: float) -> dict[str, Any]:
    return {**PV.fire_row(e, now), "reason": _short(e.get("reason", ""))}


# -- the alert stage: findings through the wake sinks ---------------------------------------------


def alerts_stage(env: ST.TickEnv, rep: ST.TickReport) -> None:
    """Tell the agents subscribed to `schedule_alert` about each finding once (the dedupe key is the
    wake reason, so a repeated tick delivers nothing). Does nothing when nobody is subscribed."""
    subscribers = [
        a for a, keys in (env.cfg.wake.subscriptions or {}).items() if WAKE_KEY in (keys or [])
    ]
    if not subscribers:
        return

    def undelivered(st: State, events: list) -> list:
        found = findings(env.repo, env.cfg, st, rep.now)
        sent = {(e.subject, (e.data or {}).get("reason")) for e in events if e.kind == "wake.sent"}
        return [
            (a, f) for f in found for a in subscribers if (a, f"{WAKE_KEY} {f.key}") not in sent
        ]

    held = ST.judged(env)
    if held is not None and not undelivered(*held):
        return
    st = ST.read_state(env.log)
    if st is None:
        return
    todo = undelivered(st, view_events(env.log))
    if env.dry_run:
        rep.stages["alerts"] = f"{len(todo)} to deliver"
        return
    for agent, f in todo[: max(1, int(env.cfg.scheduler.max_fires_per_tick))]:
        sinks.wake(env.log, env.cfg, env.repo, agent, f"{WAKE_KEY} {f.key}", f.line())
        rep.stages["alerts"] = f"delivered {len(todo[: int(env.cfg.scheduler.max_fires_per_tick)])}"


ST.STAGES.register(alerts_stage, "alerts")
