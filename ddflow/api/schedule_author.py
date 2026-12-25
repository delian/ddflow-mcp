"""Manage scheduled jobs like everything else (B-sched-author): add, edit, remove, enable, disable,
pause, append and run now, with the add-time duplicate and conflict check.

The writers of the `schedule.*` events are `api.schedule` (validation from SJ-fields and the time
grammar of SJ-time-spec, the echo of the next fire times); this module is the authoring surface over
them, shared by the CLI (`ddflow schedule ...`, alias `jobs`) and the one MCP action:

* WHO wrote it decides what it may do (`services.identity.is_agent`): an agent's new job starts
  DISABLED (a person enables it; SJ-trust-authoring adds the trust step on top), an agent cannot enable
  one, and a person's may be edited or removed by either, with the history kept in the log.
* ADD refuses an id already used and an identical twin (same triggers or cadence, same action and scope);
  the twin check is bypassed only by saying so. Jobs it may not run beside (scope or group) are named,
  never refused: the scheduler serialises them.
* Only a job defined in the log is changed here; a file's or `[cadence]`'s is changed where it lives.
* `bindings` (moment -> action) are the same verbs under `schedule binding ...`: the seam is `KINDS`;
  SJ-moments registers the second kind. Until then they answer `unavailable`, not an error.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.registry import Registry
from ..core import clock
from ..core import outcome as O
from ..core import schedule_fields as SF
from ..core import schedule_spec as SS
from ..core.model import Schedule
from ..services import identity as ID
from ..services import jobdue as JDS
from ..services import schedule as SV
from ..services import schedule_spec as SP
from ..services import schedule_tick as ST
from ..services.logview import log_view
from . import schedule as A
from ._base import _load

#: The list-valued definition fields `append` may extend.
APPENDABLE = ("triggers", "needs", "tags", "scope_globs")
#: The authoring kinds: `job` here, `binding` when SJ-moments lands (the seam).
KINDS: Registry[Callable[..., O.Outcome]] = Registry("authoring kind")


def author_of(agent: str, *, via_mcp: bool = False) -> str:
    """`agent` when an agent made this call (the MCP surface, or a CLI under an agent identity), else
    `person`."""
    return "agent" if ID.is_agent(agent, via_mcp) else "person"


def _signature(job: Schedule) -> str:
    """What makes two jobs the same job: when they fire, what they do, on what."""
    return json.dumps(
        [job.cadence, job.triggers, job.action, sorted(job.scope_globs), job.prompt, job.mode],
        sort_keys=True,
        default=str,
    )


def _twin(defs: SV.Definitions, job: Schedule) -> str:
    mine = _signature(job)
    return next(
        (i for i, d in sorted(defs.jobs.items()) if i != job.id and _signature(d.job) == mine), ""
    )


def _conflicts(defs: SV.Definitions, job: Schedule, cfg) -> list[dict[str, Any]]:
    out = []
    for i, d in sorted(defs.jobs.items()):
        if i == job.id or not d.job.enabled:
            continue
        why = SV.conflicts(job, d.job, list(cfg.lease.shared_globs))
        if why:
            out.append({"id": i, "why": why})
    return out


def _recorded(st, defs: SV.Definitions, jid: str, kind: str) -> O.Outcome | None:
    """None when ``jid`` is a job defined in the log; else the refusal that says where it lives."""
    cur = st.schedules.get(jid)
    if cur is not None and not cur.removed:
        return None
    d = defs.jobs.get(jid)
    if d is None:
        return O.failed(kind, f"no such job {jid!r}", id=jid)
    return O.failed(kind, f"{jid} is defined by {d.source}; change it there", id=jid)


def job_add(
    repo: Path,
    jid: str,
    spec: dict[str, Any],
    *,
    agent: str = "",
    via_mcp: bool = False,
    allow_duplicate: bool = False,
) -> O.Outcome:
    """Add a job. Refused: an id in use (edit it), an identical twin (unless ``allow_duplicate``),
    and anything the schema or the time grammar refuses. An agent's job starts disabled."""
    author = author_of(agent, via_mcp=via_mcp)
    job, errors = SV.build(jid, dict(spec), author=author)
    if job is None:
        return O.failed("schedule.add", f"{jid}: " + "; ".join(errors), id=jid, errors=errors)
    _log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    if jid in defs.jobs:
        return O.failed(
            "schedule.add",
            f"{jid} already exists (defined by {defs.jobs[jid].source}): edit it, or pick another id",
            id=jid,
        )
    twin = _twin(defs, job)
    if twin and not allow_duplicate:
        return O.refused(
            "schedule.add",
            f"{jid} would be the same job as {twin} (same triggers, action and scope): edit {twin}, "
            "or add it anyway with allow_duplicate",
            id=jid,
            duplicate_of=twin,
        )
    out = A.schedule_define(repo, jid, dict(spec), agent=agent, author=author)
    if out.exit != O.OK:
        return out
    return O.ok(
        "schedule.add",
        **{
            **out.data,
            "proposed": author == "agent",
            "enabled": job.enabled and author != "agent",
            "conflicts": _conflicts(defs, job, cfg),
            "note": "proposed by an agent: disabled until a person enables it (`ddflow schedule enable "
            + jid
            + "`)"
            if author == "agent"
            else "",
        },
    )


def job_edit(
    repo: Path, jid: str, fields: dict[str, Any], *, agent: str = "", via_mcp: bool = False
) -> O.Outcome:
    """Change fields of a job defined in the log, validated before anything is written."""
    _log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    if (bad := _recorded(st, defs, jid, "schedule.edit")) is not None:
        return bad
    if "enabled" in fields:
        return O.failed("schedule.edit", "use enable / disable to switch a job on or off", id=jid)
    return A.schedule_update(
        repo, jid, dict(fields), agent=agent, author=author_of(agent, via_mcp=via_mcp)
    )


def set_enabled(
    repo: Path,
    jid: str,
    enabled: bool,
    *,
    reason: str = "",
    agent: str = "",
    via_mcp: bool = False,
) -> O.Outcome:
    """Switch a job on (a person's act) or off (anyone's). The reason is kept with the change."""
    kind = "schedule.enable" if enabled else "schedule.disable"
    author = author_of(agent, via_mcp=via_mcp)
    if enabled and author == "agent":
        return O.refused(
            kind,
            f"an agent cannot enable {jid}: a person does (`ddflow schedule enable {jid}` from their terminal)",
            id=jid,
        )
    log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    if (bad := _recorded(st, defs, jid, kind)) is not None:
        return bad
    cur = st.schedules[jid]
    ends_pause = enabled and bool(cur.paused_until)  # a person's enable ends a pause early
    if cur.enabled == enabled and not ends_pause:
        return O.nothing(kind, f"{jid} is already {'enabled' if enabled else 'disabled'}", id=jid)
    data: dict[str, Any] = {"enabled": enabled}
    if ends_pause:
        data.update(paused_until="", paused_by="")
    if reason.strip():
        data["reason"] = reason.strip()
    now, job = CLOCK.wall(), Schedule(**{**cur.__dict__, "enabled": enabled})
    restarts = SF.starts_clock(cur, job)
    if restarts and (due := SP.due_of(job, now)):
        data["due"] = due
    log.append("schedule.updated", jid, data)
    out = {"id": jid, "enabled": enabled, "why": reason.strip()}
    if enabled:
        started = now if restarts else JDS.clock_start(st, jid)
        out.update(SP.preview_job(job, now, created=started))
    return O.ok(kind, **out)


def until_instant(text: str, now: float, tz: str = "") -> tuple[float | None, str]:
    """``--until`` in the time grammar of SJ-time-spec: an instant (an ``at`` spec) or a duration from
    now (an ``in`` spec). Returns the UTC instant, or None and why it is refused."""
    text = (text or "").strip()
    if not text:
        return None, "--until needs an instant (2026-12-01T09:00Z) or a duration (2h, 3d)"
    problems = []
    for form in ("in", "at"):
        try:
            spec = SS.parse(form, text)
            got = SS.instant_of(spec, zone=SP.zone(spec.zone or tz), created=now)
        except (SS.SpecError, SS.NoZone) as exc:
            problems.append(f"{form}: {exc}")
            continue
        if got is None:
            problems.append(f"{form}: no instant")
            continue
        if got <= now:
            return (
                None,
                f"--until {text!r} is not in the future ({clock.iso_at(got, timespec='seconds')})",
            )
        return got, ""
    return None, f"--until {text!r} is neither a duration nor an instant: " + "; ".join(problems)


def pause(
    repo: Path,
    jid: str,
    *,
    until: str,
    reason: str = "",
    agent: str = "",
    via_mcp: bool = False,
    now: float | None = None,
) -> O.Outcome:
    """Pause a job until an instant (SJ-pause-until): it stays enabled, the tick records each occurrence
    before the instant skipped and resumes the job by itself at it. An agent may pause, never end or
    shorten a person's pause."""
    kind = "schedule.pause"
    at = CLOCK.wall() if now is None else now
    log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    if (bad := _recorded(st, defs, jid, kind)) is not None:
        return bad
    cur = st.schedules[jid]
    instant, why = until_instant(until, at, cur.tz)
    if instant is None:
        return O.failed(kind, why, id=jid)
    author = author_of(agent, via_mcp=via_mcp)
    stamp = clock.iso_at(instant, timespec="seconds")
    verdict: dict[str, str] = {}

    def decide() -> bool:
        """Re-made under the append lock from the log as it is NOW, so two agents racing cannot end or
        shorten a person's pause that the other just extended."""
        now_st = ST.read_state(log)
        if now_st is None:
            verdict.update(refused="the log holds what this ddflow cannot read", unreadable="1")
            return False
        job = now_st.schedules.get(jid)
        if job is None or job.removed:
            verdict["refused"] = f"{jid} is no longer defined in the log"
            return False
        verdict.update(refused="", by=author)
        held = clock.epoch(job.paused_until, default=0.0) if job.paused_until else 0.0
        if job.paused_by == "person" and held > at:
            if author == "agent" and instant < held:
                verdict["refused"] = (
                    f"{jid} is paused by a person until {job.paused_until}: an agent may extend it, "
                    "not end or shorten it"
                )
                return False
            verdict["by"] = "person"  # extending a person's pause keeps it theirs
        return True

    with log_view(), log.decide_then_append(decide) as ok:
        if ok:
            data: dict[str, Any] = {"paused_until": stamp, "paused_by": verdict["by"]}
            if reason.strip():
                data["reason"] = reason.strip()
            log.append("schedule.updated", jid, data)
    if not ok and verdict.get("unreadable"):
        return O.failed(kind, verdict["refused"], id=jid)
    if not ok:
        return O.refused(kind, verdict.get("refused") or "not paused", id=jid)
    by = verdict["by"]
    resumed = Schedule(**{**cur.__dict__, "paused_until": ""})
    return O.ok(
        kind,
        id=jid,
        paused_until=stamp,
        paused_by=by,
        why=reason.strip(),
        # the fire times from the end of the pause on, counted from when the job's clock started
        **SP.preview_job(resumed, instant, created=JDS.clock_start(st, jid)),
    )


def job_append(
    repo: Path, jid: str, field: str, value: Any, *, agent: str = "", via_mcp: bool = False
) -> O.Outcome:
    """Add ONE entry to a list field (a trigger, a need, a tag, a scope glob), keeping the rest."""
    if field not in APPENDABLE:
        return O.failed(
            "schedule.append", f"append takes one of {', '.join(APPENDABLE)}, got {field!r}", id=jid
        )
    _log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    if (bad := _recorded(st, defs, jid, "schedule.append")) is not None:
        return bad
    current = list(getattr(st.schedules[jid], field))
    if value in current:
        return O.nothing("schedule.append", f"{jid}.{field} already has that entry", id=jid)
    return A.schedule_update(
        repo, jid, {field: [*current, value]}, agent=agent, author=author_of(agent, via_mcp=via_mcp)
    )


def job_remove(repo: Path, jid: str, *, reason: str, agent: str = "") -> O.Outcome:
    """Remove a job defined in the log (kept in the log, with the reason)."""
    return A.schedule_remove(repo, jid, reason=reason, agent=agent)


def run_now(
    repo: Path, jid: str, *, dry_run: bool = False, agent: str = "", via_mcp: bool = False
) -> O.Outcome:
    """Run ONE job now, due or not: claim, run its action's runner, record the outcome (`schedule
    run`). `dry_run` says what would happen and writes nothing. An agent cannot run a job that is not
    enabled (a proposed job waits for a person); nothing is run for an action kind with no runner."""
    log, cfg, st = _load(repo, agent)
    defs = SV.definitions(repo, cfg, st)
    d = defs.jobs.get(jid)
    if d is None:
        return O.failed("schedule.run", f"no such job {jid!r}", id=jid)
    if author_of(agent, via_mcp=via_mcp) == "agent" and not d.job.enabled:
        return O.refused(
            "schedule.run",
            f"{jid} is disabled: a person enables it before an agent runs it",
            id=jid,
        )
    kind = (d.job.action or {}).get("kind", "")
    if not kind:
        return O.nothing("schedule.run", f"{jid} has no action to run (a reminder)", id=jid)
    env = ST.TickEnv(Path(repo), cfg, log, CLOCK, via="run", dry_run=dry_run, force=True)
    runner = ST.RUNNERS.get(kind)
    if runner is None:
        return O.nothing(
            "schedule.run",
            f"no runner is registered for the action kind {kind!r}: nothing ran",
            id=jid,
            rows=[ST.Row(jid, "", ST.NO_RUNNER, "no runner").data()],
        )
    row = ST.fire_now(env, d, st, defs, runner)
    return O.ok("schedule.run", id=jid, dry_run=dry_run, rows=[row.data()], state=row.state)


def binding(repo: Path, verb: str, *, agent: str = "") -> O.Outcome:
    """`schedule binding <verb>`: the same verbs for bindings, behind SJ-moments. Registered kinds are
    served; none is yet, so this says `unavailable` (never silently nothing)."""
    handler = KINDS.get("binding")
    if handler is None:
        return O.nothing(
            "schedule.binding",
            "bindings (moment -> action) arrive with SJ-moments: unavailable until then; jobs are "
            "managed with `ddflow schedule add|edit|remove|enable|disable|append|run`",
            unavailable=True,
            verb=verb,
        )
    return handler(repo, verb, agent=agent)
