"""The sections of `ddflow delta`: one builder per source, each reading the ONE folded log.

Every builder returns a `DeltaPart`: `data` for a template, `lines` for a person (the first is the
headline), `needs_person` when something in it waits on one, and `reason` when the source
could not be read. They reuse what already answers each question (approvals, the operator
queue, main state, the lane ledger, the recovery triage, the job evaluator, the change feed)
and measure nothing of their own. What describes NOW (lanes, main, approvals, recovery, due
jobs) ignores ``since``; what happened (merges, new bugs, failed runs, changes, cost) obeys it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from ...core import clock
from ...core import recovery_plan as RP
from ...core import schedule_fire as FIRE
from ...core.records.items import WORK_KINDS
from ...services import changefeed as CF
from ...services import hookdoors as HD
from ...services import jobdue as JDS
from ...services import jobs as JOBS
from ...services import lanes as LN
from ...services import mainwatch as MW
from ...services import recovery as SR
from ...services import schedule as SV
from ...services import swarm_metrics as SM
from ...services.approvals import view as V
from ...services.digest import queue as DQ
from ...services.digest.entry import Facts
from ...services.gates import running
from ...services.lanes import states as LS
from .. import controllers as CA
from ..knowledge.bug_list import BUG_SEVERITIES
from ..lifecycle.planning import plan_for
from .recovery import plan_actions
from .vigil import _open_by_severity

#: The longest quoted title, question or reason on one line: they are somebody's words.
_QUOTE = 100
_MERGE_KINDS = ("worktree.merged", "pr.merged", "merge.reconciled")
_GATE_PREFIX = "gate."
_GATE_OUTCOMES = ("passed", "failed", "unavailable", "partial", "skipped")
_FAILED_FIRES = (FIRE.FAILED, FIRE.INTERRUPTED, FIRE.UNAVAILABLE)
#: The order recovery rows are listed in: what waits on a person first.
_URGENCY = {cls: n for n, cls in enumerate((RP.OPERATOR, RP.PROPOSE, RP.SAFE_AUTO))}


@dataclass(frozen=True)
class DeltaPart:
    data: dict[str, Any] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    needs_person: bool = False
    #: Why the section could not be read; "" when it was.
    reason: str = ""


@dataclass
class DeltaContext:
    repo: Path
    log: Any
    cfg: Any
    st: Any
    now: float
    since: float
    agent: str = ""
    full: bool = False
    #: Askers whose pending asks this report does not carry (`left_to_users`).
    leave: frozenset[str] = frozenset()

    @cached_property
    def events(self) -> list:
        return self.log.read_all()

    @cached_property
    def recent(self) -> list:
        return [e for e in self.events if self.after(e.ts)]

    @cached_property
    def plan(self):
        return plan_for(
            self.repo,
            self.log,
            self.cfg,
            self.st,
            purpose="view",
            agent=self.log.agent_id,
            now=self.now,
            events=self.events,
        )

    @cached_property
    def clean(self):
        return HD._clean(self.cfg)

    @cached_property
    def main_state(self):
        return MW.current(self.repo, self.cfg, self.st, live_remote=False)

    def after(self, ts: str) -> bool:
        """Is the recorded time ``ts`` at or after ``since``? An unreadable one is not."""
        return bool(ts) and clock.epoch(ts, default=-1.0) >= self.since

    def quote(self, text: object) -> str:
        """One line of recorded text, secrets masked and cut."""
        line = " ".join(self.clean(str(text or "")).split())
        return line if len(line) <= _QUOTE else line[: _QUOTE - 3] + "..."

    def waited(self, ts: str) -> str:
        return clock.fmt_age(max(0.0, clock.age_s(ts, self.now)), "m")


def _ids(events: Iterable, kinds: tuple[str, ...]) -> list[str]:
    """The subjects of the events of ``kinds``, each once, in the order first seen."""
    return list(dict.fromkeys(e.subject for e in events if e.kind in kinds))


def _listed(ctx: DeltaContext, ids: list[str]) -> str:
    """The ids on one line, cut at ``[delta].rows`` unless the report is full."""
    cap = len(ids) if ctx.full else ctx.cfg.delta.rows
    more = f" +{len(ids) - cap} more" if len(ids) > cap else ""
    return (", ".join(ids[:cap]) or "none") + more if ids else "none"


def left_to_users(cfg: Any, log: Any, st: Any, now: float) -> frozenset[str]:
    """The askers a text delivered to whoever reads next leaves out: a user-run session's
    pending asks go to its own user."""
    askers = {r["requested_by"] for r in V.waiting_for_a_person(st, now)}
    return frozenset(CA.users_own(cfg, log, askers, for_caller=False))


def _approvals(ctx: DeltaContext) -> DeltaPart:
    rows = []
    lines = []
    for r in V.waiting_for_a_person(ctx.st, ctx.now):
        if r["requested_by"] in ctx.leave:
            continue
        question = not r["verb"]
        rows.append(
            {
                "id": r["id"],
                "type": "question" if question else "approval",
                "verb": r["verb"],
                "subject": r["subject"],
                "by": r["requested_by"],
                "requested_at": r["requested_at"],
                "expires_at": r["expires_at"],
            }
        )
        what = ctx.quote(r["text"]) if question else f"`{r['verb']}` {r['subject']}"
        lines.append(
            f"{r['id']} {rows[-1]['type']} by {r['requested_by']} "
            f"(waited {ctx.waited(r['requested_at'])}): {what}"
        )
    head = f"{len(rows)} waiting for a person" if rows else "none waiting"
    return DeltaPart({"count": len(rows), "rows": rows}, [head, *lines], needs_person=bool(rows))


def _digest(ctx: DeltaContext) -> DeltaPart:
    queue = DQ.build(ctx.st, ctx.cfg, ctx.now, Facts(main=ctx.main_state))
    waiting = V.waiting_for_a_person(ctx.st, ctx.now)
    left = {r["id"] for r in waiting if r["requested_by"] in ctx.leave}
    entries = [e for e in queue.entries if e.id.partition(":")[2] not in left]
    owners = Counter(e.owner for e in entries)
    severity = Counter(e.severity for e in entries)
    mine = [e for e in queue.for_operator() if e.id.partition(":")[2] not in left]
    data = {
        "total": len(entries),
        "operator": len(mine),
        "lead": owners.get("lead", 0),
        "by_severity": dict(severity),
        "operator_ids": [e.id for e in mine],
        "gaps": list(queue.gaps),
    }
    head = f"{len(mine)} wait on the operator, {data['lead']} on a lead (ddflow digest)"
    lines = [head, *(f"[{e.severity}] {e.id}" for e in mine)]
    return DeltaPart(data, lines, needs_person=bool(mine))


def _main(ctx: DeltaContext) -> DeltaPart:
    state = ctx.main_state
    return DeltaPart(state.compact(ctx.cfg), [ctx.quote(state.line())])


def _lanes(ctx: DeltaContext) -> DeltaPart:
    rows = [
        lane.as_dict(ctx.now)
        for lane in LN.build(
            ctx.events, ctx.st, ctx.cfg, ctx.now, ctx.plan, probe=running.running_since(ctx.repo)
        )
    ]

    def pick(states: tuple[str, ...]) -> list[dict[str, Any]]:
        keys = ("name", "item", "state", "step", "for_s", "heartbeat_age_s", "end_class", "remedy")
        return [{k: r[k] for k in keys} for r in rows if r["state"] in states]

    live, stale, stopped = pick((LS.WORKING,)), pick((LS.STALE,)), pick(LS.UNFINISHED)
    data = {
        "live": live,
        "stale": stale,
        "stopped_unfinished": stopped,
        "other_by_state": dict(
            Counter(r["state"] for r in rows if r["state"] not in (*LS.ACTIVE, *LS.UNFINISHED))
        ),
    }
    lines = [f"{len(live)} live, {len(stale)} stale, {len(stopped)} stopped unfinished"]
    for r in (*stopped, *stale, *live):
        ended = f" ({r['end_class']})" if r["end_class"] else ""
        lines.append(
            f"[{r['state']}{ended}] {r['name']} on {r['item'] or '-'} "
            f"step {r['step'] or '-'} for {clock.fmt_age(r['for_s'], 'm')}"
        )
    return DeltaPart(data, lines)


def _recovery(ctx: DeltaContext) -> DeltaPart:
    facts, recoveries, actions = plan_actions(
        ctx.repo, ctx.log, ctx.cfg, ctx.st, ctx.agent, view=True
    )
    # no `evidence` blob: `ddflow recover --all --plan` is the place for it
    found = [
        {"item": a.item, "cls": a.cls, "reason": ctx.quote(a.reason), "command": a.command}
        for a in sorted(actions, key=lambda a: _URGENCY.get(a.cls, len(_URGENCY)))
    ]
    classes = dict(Counter(a["cls"] for a in found))
    holding = [r.item for r in recoveries if r.salvageable is not False]
    data = {
        "count": len(found),
        "classes": classes,
        "holding_or_unmeasured_work": holding,
        "actions": found,
        "paused": facts.kill_switch,
    }
    head = (
        f"{len(found)} to recover "
        f"({', '.join(f'{n} {c}' for c, n in sorted(classes.items())) or 'none'}), "
        f"{len(holding)} holding or unmeasured work"
    )
    lines = [head, *(f"{a['item']}: {a['cls']} {a['reason']}" for a in found)]
    return DeltaPart(data, lines, needs_person=bool(classes.get(RP.OPERATOR)))


def _failed_runs(ctx: DeltaContext) -> list[dict[str, Any]]:
    """Scheduled occurrences and background jobs that did not succeed since ``since``."""
    failed: dict[tuple[str, str], dict[str, Any]] = {}
    finished: set[tuple[str, str]] = set()
    # from the events: `State.schedule_fires` keeps only each job's last few fires
    for e in ctx.recent:
        if e.kind != "schedule.fire.finished":
            continue
        run = (e.subject, str(e.data.get("key", "")))
        finished.add(run)
        outcome = str(e.data.get("outcome", ""))
        if outcome not in _FAILED_FIRES:
            failed.pop(run, None)  # the last word on an occurrence wins
            continue
        failed[run] = {
            "job": e.subject,
            "kind": "scheduled",
            "outcome": outcome,
            "at": e.ts,
            "reason": ctx.quote(e.data.get("reason")),
        }
    for jid, runs in ctx.st.cadences.items():
        for record in runs:
            run = JDS.run_of(record)
            # an occurrence with a fire outcome was settled above
            if (jid, run.key) in finished:
                continue
            if not run.ok and ctx.after(str(record.get("at", ""))):
                failed.setdefault(
                    (jid, run.key),
                    {
                        "job": jid,
                        "kind": "scheduled",
                        "outcome": "failed",
                        "at": record["at"],
                        "reason": ctx.quote(record.get("result")),
                    },
                )
    out = list(failed.values())
    # from the events too: a job id started again replaces its record in the state
    for e in ctx.recent:
        code = e.data.get("exit_code")
        if e.kind == "job.ended" and code != 0:
            out.append(
                {
                    "job": e.subject,
                    "kind": "background",
                    "outcome": f"exit {code}" if code is not None else "unknown",
                    "at": e.ts,
                    "reason": ctx.quote(e.data.get("note")),
                }
            )
    return sorted(out, key=lambda f: f["at"], reverse=True)


def _unended(ctx: DeltaContext) -> list[dict[str, Any]]:
    """Jobs whose process is over without success and no `job.ended` says so. When they died is
    not recorded, so they describe now, not the window."""
    return [
        {"job": r["id"], "outcome": r["state"], "exit_code": r["exit_code"]}
        for r in SR.job_rows(ctx.st, JOBS)
        if r["exit_code"] != 0
    ]


def _jobs(ctx: DeltaContext) -> DeltaPart:
    defs = SV.definitions(ctx.repo, ctx.cfg, ctx.st)
    verdicts = JDS.evaluate(ctx.cfg, ctx.st, defs, ctx.now)
    due = [{"job": v.job, "reason": v.reason} for v in verdicts if v.state == "due"]
    unreadable = [
        {"job": v.job, "reason": v.reason}
        for v in verdicts
        if v.state in ("unavailable", "unknown-kind")
    ]
    failed, unended = _failed_runs(ctx), _unended(ctx)
    data = {
        "due": due,
        "failed": failed,
        "unrecorded": unended,
        "unavailable": unreadable,
        "definition_errors": [ctx.quote(e) for e in defs.errors],
    }
    head = (
        f"{len(due)} due, {len(failed)} failed since, {len(unended)} ended unrecorded, "
        f"{len(unreadable)} unavailable"
    )
    lines = [
        head,
        *(f"failed: {f['job']} {f['outcome']} {f['reason']}".rstrip() for f in failed),
        *(f"unavailable: {u['job']} {ctx.quote(u['reason'])}" for u in unreadable),
        *(f"definition error: {e}" for e in data["definition_errors"]),
        *(f"due: {d['job']}" for d in due),
    ]
    return DeltaPart(data, lines)


def _progress(ctx: DeltaContext) -> DeltaPart:
    work = [i for i in ctx.st.items.values() if i.kind in WORK_KINDS and not i.removed]
    gates = Counter(
        e.kind.removeprefix(_GATE_PREFIX)
        for e in ctx.recent
        if e.kind.startswith(_GATE_PREFIX) and e.kind.removeprefix(_GATE_PREFIX) in _GATE_OUTCOMES
    )
    data = {
        "completed": _ids(ctx.recent, ("item.completed",)),
        "merged": _ids(ctx.recent, _MERGE_KINDS),
        "claimed": _ids(ctx.recent, ("lease.acquired",)),
        "gates": {k: gates.get(k, 0) for k in _GATE_OUTCOMES},
        "open": dict(Counter(i.state for i in work if not i.terminal)),
        "ready": len(ctx.plan.ready),
    }
    open_line = ", ".join(f"{n} {s}" for s, n in sorted(data["open"].items())) or "nothing open"
    gate_line = ", ".join(f"{n} {k}" for k, n in data["gates"].items() if n) or "none"
    lines = [
        f"{len(data['completed'])} completed, {len(data['merged'])} merged, "
        f"{len(data['claimed'])} claimed; now {open_line}, {data['ready']} ready",
        f"completed: {_listed(ctx, data['completed'])}",
        f"merged: {_listed(ctx, data['merged'])}",
        f"claimed: {_listed(ctx, data['claimed'])}",
        f"gates: {gate_line}",
    ]
    return DeltaPart(data, lines)


def _severity(bug: Any) -> str:
    sev = (bug.severity or "").strip().lower()
    return sev if sev in BUG_SEVERITIES else "unspecified"


def _bugs(ctx: DeltaContext) -> DeltaPart:
    # worst first, so a cut list keeps the critical ones
    order = (*sorted(BUG_SEVERITIES, key=BUG_SEVERITIES.index, reverse=True), "unspecified")
    new = sorted(
        (b for b in ctx.st.bugs.values() if ctx.after(b.found_at)),
        key=lambda b: (order.index(_severity(b)), b.found_at, b.id),
    )
    rows = [
        {
            "id": b.id,
            "severity": _severity(b),
            "title": ctx.quote(b.title or b.summary),
            "open": b.open,
            "found_at": b.found_at,
        }
        for b in new
    ]
    counts = dict.fromkeys(order, 0)
    counts.update(Counter(r["severity"] for r in rows))
    # from the events: a later reopen clears the record's `fixed_at`
    fixed = _ids(ctx.recent, ("bug.fixed",))
    data = {
        "new": rows,
        "new_by_severity": counts,
        "fixed": fixed,
        "open_by_severity": _open_by_severity(ctx.st.bugs),
    }
    split = ", ".join(f"{n} {s}" for s, n in counts.items() if n) or "none"
    lines = [f"{len(rows)} new ({split}), {len(fixed)} fixed"]
    lines.extend(f"[{r['severity']}] {r['id']}: {r['title']}" for r in rows)
    return DeltaPart(data, lines)


def _changes(ctx: DeltaContext) -> DeltaPart:
    found = [
        e
        for e in CF.changes(ctx.events, 0, binding_kinds=HD._binding_kinds(), clean=ctx.clean)
        if ctx.after(e.at)
    ]
    found.sort(key=lambda e: (not e.binding, e.lamport, e.id))
    data = {
        "total": len(found),
        "binding": sum(e.binding for e in found),
        "by_kind": dict(Counter(e.kind for e in found)),
        "rows": [
            {"kind": e.kind, "id": e.id, "verb": e.verb, "by": e.by, "binding": e.binding}
            for e in found
        ],
    }
    lines = [f"{data['total']} changed, {data['binding']} binding (ddflow changes)"]
    lines.extend(f"{'[binding] ' if e.binding else ''}{e.kind} {e.id} {e.verb}" for e in found)
    return DeltaPart(data, lines)


def _cost(ctx: DeltaContext) -> DeltaPart:
    """Recorded dollars since ``since``. With no figure on any event this is unavailable: a
    lane whose usage was not read is unknown spend, not free."""
    usd, measured = SM.recorded_cost(ctx.recent)
    ends = [e for e in ctx.recent if e.kind == "lane.ended"]
    unmeasured = sum(1 for e in ends if not SM.recorded_cost([e])[1])
    data = {
        "usd": usd if measured else None,
        "events_with_cost": measured,
        "runs_unmeasured": unmeasured,
    }
    if not measured:
        return DeltaPart(data, reason="no event since then carries a cost (cost_usd)")
    note = f" ({unmeasured} lane run(s) unmeasured: the total is a floor)" if unmeasured else ""
    return DeltaPart(data, [f"${usd:.2f} recorded in {measured} event(s){note}"])


#: id -> (title, builder), in the default order: what waits on a person comes first.
SECTIONS: dict[str, tuple[str, Callable[[DeltaContext], DeltaPart]]] = {
    "approvals": ("Approvals and questions", _approvals),
    "digest": ("Operator queue", _digest),
    "main": ("Main", _main),
    "lanes": ("Lanes", _lanes),
    "recovery": ("Recoverable work", _recovery),
    "jobs": ("Jobs", _jobs),
    "progress": ("Progress", _progress),
    "bugs": ("Bugs", _bugs),
    "changes": ("Rules, decisions, lessons", _changes),
    "cost": ("Cost", _cost),
}
