"""Scheduled jobs and event triggers (D-sched-no-daemon, D-sched-triggers-separate).

`schedule_list` / `schedule_show` / `schedule_search` read the merge of the event log,
`.ddflow/schedules/*.toml` and `[cadence]` (`services.schedule.definitions`).

`schedule_define` / `schedule_update` / `schedule_remove` are the WRITERS of the
`schedule.*` events: each validates first and writes nothing when the definition is
wrong -- a bad field, a needs naming no job, a needs cycle. They are the layer the
authoring surfaces (duplicate check, enable/disable, MCP) are built on.

The graph checks read the log, then append: two writers racing can each pass and
together close a cycle (or remove a job the other just made a need). Nothing is lost --
`definitions` reports the cycle on every read -- but the refusal is best-effort, not a
lock; the last writer's definition stands.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import clock
from ..core import jobwhen as JW
from ..core import outcome as O
from ..core import schedule_fields as SF
from ..core import schedule_spec as SS
from ..core.model import SCHEDULE_FIELDS, Schedule, State
from ..services import cadence as CAD
from ..services import jobdue as JD
from ..services import jobwhen_grammar as JG
from ..services import schedule as SV
from ..services import schedule_doctor as SD
from ..services import schedule_spec as SP
from ..services import triggers as TR
from ..services.items import TaskDraft, add_task
from ..services.logview import log_view, strict_view
from ._base import _load

#: The registered due evaluators whose passes are jobs now (judged by `core.jobdue`).
JOB_EVALUATORS = frozenset({"count", "calendar"})
#: The `schedule preview` form that echoes a condition instead of fire times (SJ-when-wiring).
WHEN_FORM = "when"


def _when_echo(job: Schedule) -> dict[str, Any]:
    """What a write shows back of the job's condition (`Compiled.echo()`), nothing when it has none."""
    if not job.when:
        return {}
    try:
        return {"when": JG.compile_when(job.when).echo()}
    except JW.WhenError:
        # a definition was validated before it got here; a fact removed since: say it, never raise
        text, problem = JG.canonical_of(job.when)
        return {"when": {"canonical": text, "problem": problem}}


def _row(d) -> dict[str, Any]:
    """A job's row with its condition as canonical text (`condition`, "" when it has none) and, for a
    stored condition that no longer compiles, `condition_problem` (the refusal)."""
    text, problem = JG.canonical_of(d.job.when)
    return {**d.row(), "condition": text, **({"condition_problem": problem} if problem else {})}


def _defs(repo: Path, agent: str = ""):
    log, cfg, st = _load(repo, agent)
    return log, cfg, st, SV.definitions(repo, cfg, st)


def _observed(cfg, st, defs, now: float | None) -> dict[str, dict[str, Any]]:
    """Last run, next run, late-by, failures in a row, the paused flag and the history of every job
    (`services.schedule_doctor.observe`): a pure read, `now` the Clock port's reading unless given."""
    return SD.observe(cfg, st, defs, CLOCK.wall() if now is None else now)


def schedule_list(
    repo: Path,
    *,
    tag: str = "",
    enabled_only: bool = False,
    agent: str = "",
    now: float | None = None,
) -> O.Outcome:
    """Every job, by id, with where it is defined and what it last did and does next (`observed`,
    without the history: `show` has that). Exit 2 when there is none; the definition problems found
    on the way are carried, never hidden. Appends nothing."""
    _log, cfg, st, defs = _defs(repo, agent)
    seen = _observed(cfg, st, defs, now)
    rows = [
        {**_row(d), "observed": _compact(seen.get(_jid, {}))}
        for _jid, d in sorted(defs.jobs.items())
        if (not tag or tag in d.job.tags) and (d.job.enabled or not enabled_only)
    ]
    if not rows:
        return O.nothing("schedule.list", "no scheduled jobs", rows=[], count=0, errors=defs.errors)
    return O.ok("schedule.list", rows=rows, count=len(rows), errors=defs.errors)


def schedule_due(
    repo: Path, *, now: float | None = None, show_all: bool = False, agent: str = ""
) -> O.Outcome:
    """What is due now. Every defined job -- the `[cadence]` passes included -- is judged by
    `core.jobdue` (calendar, task and phase counters, needs, missed policy, jitter, run key);
    the other periodic passes (lessons growth, stale exports, unproven phases, health, roadmap
    review) are the registered evaluators' rows, as `ddflow cadence` lists them. `now` is the
    Clock port's reading unless a caller (a test, `--now`) names an instant. `show_all` adds the
    jobs that are not due, with the reason (waiting, skipped, disabled, already ran, next due).
    Exit 2 when nothing is due, 1 when a cadence knob cannot be read."""
    _log, cfg, st = _load(repo, agent)
    try:
        calendar = SV.calendar(cfg)
    except ValueError as exc:
        return O.failed("schedule.due", str(exc), due=[])
    at = CLOCK.wall() if now is None else now
    defs = SV.definitions(repo, cfg, st)
    verdicts = JD.evaluate(cfg, st, defs, at)
    others = [
        row
        for name, evaluate in CAD.evaluators().items()
        if name not in JOB_EVALUATORS  # the jobs above already cover the count and calendar passes
        for row in evaluate(CAD.DueContext(repo, cfg, st, calendar, at))
    ]
    due = [v.row() for v in verdicts if v.due] + others
    data: dict[str, Any] = {
        "due": due,
        "count": len(due),
        "now": clock.iso_at(at),
        "errors": defs.errors,
    }
    if show_all:
        data["jobs"] = [v.row() for v in verdicts]
    if not due:
        return O.nothing("schedule.due", "no scheduled pass is due", **data)
    return O.ok("schedule.due", **data)


def schedule_preview(
    form: str,
    text: str,
    *,
    tz: str = "",
    count: int = SP.ECHO_COUNT,
    on_gap: str = "shift",
    on_fold: str = "first",
) -> O.Outcome:
    """The next fire times of a time spec, local to its zone and in UTC, and the grammar's warnings,
    writing nothing (a pure read: what a write echoes, available before the write). The form `when`
    echoes a CONDITION instead: its canonical text, the facts it reads and its size, or the refusal
    naming the column."""
    if form == WHEN_FORM:
        try:
            echo = JG.compile_when(text).echo()
        except JW.WhenError as exc:
            return O.failed("schedule.preview", f"when {text!r}: {exc}", form=form, text=text)
        return O.ok("schedule.preview", form=form, text=text, when=echo, next_fires=[])
    if form not in SS.FORMS:
        return O.failed(
            "schedule.preview",
            f"a time spec is one of {', '.join(SS.FORMS)} (or {WHEN_FORM} for a condition), got {form!r}",
        )
    try:
        SS.parse(form, text)
    except SS.SpecError as exc:
        return O.failed("schedule.preview", f"{form} {text!r}: {exc}")
    if tz and SP.zone(tz) is None:
        return O.failed(
            "schedule.preview", f"tz {tz!r} is not a time zone this host knows (unavailable)"
        )
    job = Schedule(
        id="preview", triggers=[{"kind": "time", form: text}], tz=tz, on_gap=on_gap, on_fold=on_fold
    )
    shown = SP.preview_job(job, CLOCK.wall(), count)
    if shown.get("problems"):
        return O.failed("schedule.preview", "; ".join(shown["problems"]), **shown)
    return O.ok("schedule.preview", form=form, text=text, **shown)


def _compact(observed: dict[str, Any]) -> dict[str, Any]:
    """A job's observed row for the list: everything but the history, which is counted."""
    return {
        **{k: v for k, v in observed.items() if k != "history"},
        "history_count": len(observed.get("history", [])),
    }


def schedule_show(repo: Path, jid: str, *, agent: str = "", now: float | None = None) -> O.Outcome:
    """One job: its definition and source, what it needs and what needs it, the enabled
    jobs it may not run beside, its runs (`cadence.ran` under its id) and what it last did and does
    next (`observed`, with the bounded history). Appends nothing."""
    _log, cfg, st, defs = _defs(repo, agent)
    d = defs.jobs.get(jid)
    if d is None:
        gone = st.schedules.get(jid)
        why = f" (removed: {gone.removed})" if gone is not None and gone.removed else ""
        return O.failed("schedule.show", f"no such job {jid!r}{why}", id=jid)
    return O.ok(
        "schedule.show",
        **_row(d),
        needed_by=sorted(i for i, o in defs.jobs.items() if jid in o.job.needs),
        conflicts=SV.conflicts_of(defs, jid, cfg),
        runs=list(st.cadences.get(jid, [])),
        observed=_observed(cfg, st, defs, now).get(jid, {}),
        errors=[e for e in defs.errors if SV.concerns(e, jid)],
    )


def schedule_search(repo: Path, query: str, *, agent: str = "") -> O.Outcome:
    """Jobs matching every word of `query` (id, title, tags, prompt, needs, scope, group)."""
    _log, _cfg, _st, defs = _defs(repo, agent)
    rows = [_row(d) for d in SV.search(defs, query)]
    if not rows:
        return O.nothing(
            "schedule.search",
            f"no job matches {query!r}",
            rows=[],
            count=0,
            query=query,
            errors=defs.errors,
        )
    return O.ok("schedule.search", rows=rows, count=len(rows), query=query, errors=defs.errors)


def _graph_refusal(kind: str, jid: str, defs, job) -> O.Outcome | None:
    """The graph problems `job` brings with it: a needs of its own naming no job, or a
    cycle through it -- refused even when the definition it replaces had the same
    problem. Problems of OTHER jobs that were there before it are theirs, not refused here."""
    jobs = {i: d.job for i, d in defs.jobs.items()}
    before = set(SV.graph_errors(jobs))
    jobs[jid] = job
    after = [e for e in SV.graph_errors(jobs) if e not in before or SV.concerns(e, jid)]
    if after:
        return O.failed(kind, f"{jid}: " + "; ".join(after), id=jid, errors=after)
    return None


def schedule_define(
    repo: Path, jid: str, spec: dict[str, Any], *, agent: str = "", author: str = "person"
) -> O.Outcome:
    """Record a WHOLE job definition (`schedule.defined`). A field `spec` leaves out takes
    its default, so defining an existing id replaces it; a removed id comes back."""
    job, errors = SV.build(jid, dict(spec), author=author)
    if job is None:
        return O.failed("schedule.defined", f"{jid}: " + "; ".join(errors), id=jid, errors=errors)
    log, _cfg, st, defs = _defs(repo, agent)
    cur = st.schedules.get(jid)
    refusal = _graph_refusal("schedule.defined", jid, defs, job)
    if refusal is not None:
        return refusal
    data = {name: getattr(job, name) for name in SCHEDULE_FIELDS if name in spec}
    if author == "agent":
        data["enabled"] = False  # an agent proposes; a person enables (SJ-fields)
    now = CLOCK.wall()
    after = Schedule(**{**asdict(job), "enabled": bool(data.get("enabled", job.enabled))})
    if (cur is None or SF.starts_clock(cur, after)) and (due := SP.due_of(after, now)):
        data["due"] = due
    log.append("schedule.defined", jid, data)
    shadowed = defs.jobs.get(jid)
    return O.ok(
        "schedule.defined",
        id=jid,
        replaced=bool(shadowed and shadowed.source == SV.SOURCE_LOG),
        shadows=[shadowed.source] if shadowed and shadowed.source != SV.SOURCE_LOG else [],
        **SP.preview_job(job, now, created=now),  # the next fire times in the job zone and UTC
        **_when_echo(job),  # the condition as it was understood
    )


def _clock_start(st: State, jid: str) -> float | None:
    """When the recorded job's clock started, for the fire times an edit echoes."""
    return clock.epoch(st.schedule_armed.get(jid, ""), default=0.0) or None


def schedule_update(
    repo: Path, jid: str, fields: dict[str, Any], *, agent: str = "", author: str = "person"
) -> O.Outcome:
    """Change some fields of a RECORDED job (`schedule.updated`). A job defined only by a
    file or by `[cadence]` is changed where it is defined, not here."""
    log, _cfg, st, defs = _defs(repo, agent)
    cur = st.schedules.get(jid)
    if cur is None or cur.removed:
        d = defs.jobs.get(jid)
        where = f" -- it is defined by {d.source}; change it there" if d is not None else ""
        return O.failed("schedule.updated", f"no recorded job {jid!r}{where}", id=jid)
    clean, errors = SV.normalize(dict(fields), partial=True, author=author)
    if not errors and jid in clean.get("needs", []):
        errors.append(f"{jid} cannot need itself")
    if errors:
        return O.failed("schedule.updated", f"{jid}: " + "; ".join(errors), id=jid, errors=errors)
    changed = {k: v for k, v in clean.items() if getattr(cur, k) != v}
    if not changed:
        return O.nothing("schedule.updated", f"{jid}: nothing changed", id=jid, changed=[])
    job = Schedule(**{**asdict(cur), **changed})
    refusal = _graph_refusal("schedule.updated", jid, defs, job)
    if refusal is not None:
        return refusal
    now = CLOCK.wall()
    restarts = SF.starts_clock(cur, job)
    due = SP.due_of(job, now) if restarts else {}
    log.append("schedule.updated", jid, {**changed, **({"due": due} if due else {})})
    return O.ok(
        "schedule.updated",
        id=jid,
        changed=sorted(changed),
        **SP.preview_job(job, now, created=now if restarts else _clock_start(st, jid)),
        **_when_echo(job),
    )


def schedule_remove(repo: Path, jid: str, *, reason: str, agent: str = "") -> O.Outcome:
    """Remove a recorded job (`schedule.removed`), with the reason. Kept in the log; it
    also hides a file or `[cadence]` job of the same id. Refused while another job needs it."""
    if not (reason or "").strip():
        return O.failed("schedule.removed", "a removal needs --reason", id=jid)
    log, _cfg, st, defs = _defs(repo, agent)
    cur = st.schedules.get(jid)
    if cur is None or cur.removed:
        return O.failed("schedule.removed", f"no recorded job {jid!r}", id=jid)
    users = sorted(i for i, d in defs.jobs.items() if jid in d.job.needs and i != jid)
    if users:
        return O.refused(
            "schedule.removed",
            f"{', '.join(users)} need {jid}: remove or change them first",
            id=jid,
            needed_by=users,
        )
    log.append("schedule.removed", jid, {"reason": reason.strip()})
    return O.ok("schedule.removed", id=jid, why=reason.strip())


# -- triggers (D-sched-triggers-separate, D-trigger-actions-create-items) --------------------


def _triggers(repo: Path, agent: str = ""):
    log, cfg, st, defs = _defs(repo, agent)
    trigs, errors = TR.load(repo, defs.jobs)
    return log, cfg, st, defs, trigs, errors


def _trigger_row(st, t) -> dict[str, Any]:
    fires = st.trigger_fires.get(t.id, [])
    return {
        **asdict(t),
        "fires": len(fires),
        "open": sorted(
            i
            for i, m in st.trigger_items.items()
            if m.get("trigger") == t.id and TR.outcome(st, i) == "open"
        ),
        "held": TR._held(st, t) >= t.breaker,
    }


def trigger_list(repo: Path, *, agent: str = "") -> O.Outcome:
    """Every trigger defined in `.ddflow/triggers/`, by id, and the files that are broken."""
    _log, _cfg, st, _defs, trigs, errors = _triggers(repo, agent)
    rows = [_trigger_row(st, t) for _tid, t in sorted(trigs.items())]
    if not rows:
        return O.nothing("trigger.list", "no triggers", rows=[], count=0, errors=errors)
    return O.ok("trigger.list", rows=rows, count=len(rows), errors=errors)


def trigger_show(repo: Path, tid: str, *, agent: str = "") -> O.Outcome:
    """One trigger: its definition, fires, open remediations, whether its breaker holds,
    and the last suppressions."""
    _log, _cfg, st, _defs, trigs, errors = _triggers(repo, agent)
    t = trigs.get(tid)
    if t is None:
        why = "; ".join(e for e in errors if f"/{tid}.toml" in e)
        return O.failed(
            "trigger.show", f"no such trigger {tid!r}" + (f": {why}" if why else ""), id=tid
        )
    return O.ok(
        "trigger.show",
        **_trigger_row(st, t),
        history=list(st.trigger_fires.get(tid, [])),
        suppressed=list(st.trigger_suppressed.get(tid, []))[-TR.SHOWN_SUPPRESSIONS :],
    )


class _Unreadable(Exception):
    """The trigger evaluator met an event log it cannot fully read."""


def trigger_evaluate(
    repo: Path, *, now: str = "", dry_run: bool = False, quiet_idle: bool = False, agent: str = ""
) -> O.Outcome:
    """Evaluate every trigger against the log NOW and act: a met condition files its
    remediation items (`trigger.fired` + `task.added`) or is recorded as suppressed with
    the reason; the run itself is `trigger.evaluated`. `dry_run` writes nothing. Exit 2
    when no condition is met (nothing recorded but the run).

    Decided from a log nothing has appended to since: two evaluators started at once
    would otherwise both see a key with no open remediation, or the hourly cap not yet
    reached, and both file (rubber-duck and roborev). The read and the fold happen
    OUTSIDE the append lock, as a claim's do (`EventLog.decide_then_append`); under the lock a
    few `stat` calls prove the log did not grow, and only if it did is the decision made again,
    with NOW taken again, before anything is written: from the appended events applied to the
    held view (`logview.strict_view`), or from the whole log when the view cannot prove that
    only appends happened. A dry run
    takes no lock: its answer is what a run would decide from the log as it was read, except
    that a fire the item checks refuse (`item_refused`) is only found out when a run applies
    it.

    ``quiet_idle`` is the lazy tick's: a pass that decided nothing records no `trigger.evaluated`,
    so evaluating at every brief does not grow the log."""
    log, cfg, _st = _load(repo, agent)
    given = TR.ts(now) if now else None
    if now and given is None:
        return O.failed("trigger.evaluated", f"--now {now!r} is not an ISO timestamp")

    def decide():
        # An event this ddflow cannot read -- what a strict fold refuses (a new verb of a
        # family it handles, a newer schema or payload), or a line it cannot parse -- could be
        # the open remediation or a fire the cap must count: deciding without it could file
        # twice (critic, roborev). Refuse instead. A kind of a wholly foreign family is
        # counted, not refused (`core.model.fold`).
        try:
            st, events = strict_view(log)
        except ValueError as exc:
            raise _Unreadable(str(exc)) from exc
        defs = SV.definitions(repo, cfg, st)
        trigs, errors = TR.load(repo, defs.jobs)
        at = given or clock.now_utc()
        cap = cfg.triggers.max_fires_per_hour  # D-trigger-cap-knob
        return at, st, defs, trigs, errors, TR.evaluate(st, events, trigs, at, max_per_hour=cap)

    try:
        if dry_run:
            at, st, defs, trigs, errors, decisions = decide()
        else:
            with log_view(), log.decide_then_append(decide) as decided:
                at, st, defs, trigs, errors, decisions = decided
                if decisions or not quiet_idle:
                    _apply(log, cfg, st, defs, trigs, decisions, at, errors)
    except _Unreadable as exc:  # raised before anything is written
        return O.failed(
            "trigger.evaluated",
            f"the log holds what this ddflow cannot read ({exc}): nothing was evaluated "
            f"or written. A newer ddflow wrote it (upgrade) or a line is damaged "
            f"(`ddflow doctor`).",
        )
    fired = sum(1 for d in decisions if d.fire)
    data = {"decisions": [asdict(d) for d in decisions], "errors": errors, "fired": fired}
    if dry_run:
        data["dry_run"] = True
    if not decisions:
        return O.nothing("trigger.evaluated", "no trigger condition is met", **data)
    return O.ok("trigger.evaluated", **data)


def triggers_idle(repo: Path, cfg, st, events: list, now: str) -> bool:
    """Would a quiet `trigger_evaluate` at ``now`` decide nothing, judged from a load somebody
    already made? Read-only. A quiet pass says nothing of a trigger file that does not load."""
    trigs, _errors = TR.load(repo, SV.definitions(repo, cfg, st).jobs)
    if (at := TR.ts(now)) is None:
        return False
    return not TR.evaluate(st, events, trigs, at, max_per_hour=cfg.triggers.max_fires_per_hour)


def _apply(log, cfg, st, defs, trigs, decisions, at, errors) -> None:
    """Write what `decisions` decided: each fire's item and `trigger.fired`, each
    suppression, then the run. The caller holds the log lock."""
    taken = set(st.items)
    for d in decisions:
        item = None
        if d.fire:
            trig = trigs[d.trigger]
            item = TR.item_for(trig, defs.jobs[trig.action["job"]].job, d, taken, st)
            taken.add(item["id"])
            added = add_task(
                log,
                st,
                cfg,
                TaskDraft.from_data(item["id"], item["data"]),
                dedupe="a trigger's remediation; one open per dedupe key",
            )
            if not added.ok:  # e.g. `action.phase` names no phase: nothing was filed
                d.fire, d.reason, d.detail = False, "item_refused", added.problem
        if not d.fire:
            log.append(
                "trigger.suppressed",
                d.trigger,
                {"key": d.key, "reason": d.reason, "detail": d.detail, "events": d.events},
            )
            continue
        trig = trigs[d.trigger]
        log.append(
            "trigger.fired",
            d.trigger,
            {
                "key": d.key,
                "items": [item["id"]],
                "hop": d.hop,
                "digest": trig.digest(),
                "job": trig.action["job"],
                "events": d.events,
            },
        )
        d.items = [item["id"]]
    log.append(
        "trigger.evaluated",
        "triggers",
        {
            "now": at.isoformat(),
            "triggers": sorted(trigs),
            "fired": sum(1 for d in decisions if d.fire),
            "suppressed": sum(1 for d in decisions if not d.fire),
            "errors": errors,
        },
    )
