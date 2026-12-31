"""`recover`: crashed agents' leases and orphaned worktrees, and the recovery plan.

The pure triage is `core.recovery_plan`; `services.recovery` applies the SAFE_AUTO half a
plan triaged. Moved out of `health.py` (B92f2fe5750): that module grew past the module-split
cap, and `recover` (with the recovery-plan imports it alone needs) is one whole area.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core import recovery_plan as RP
from ...core.model import fold
from ...core.plain import plain
from ...infra.worktree import absolutise
from ...services import jobs as JOBS
from ...services import leases as L
from ...services import mergequeue as MQ
from ...services import recovery as SR
from ...services import recovery_scope as RS
from ...services import recovery_trigger as RTR
from ...services.cleanup.dispose import record_item_removed
from ...services.gates import running as RUN
from ...views.markdown import harness_line, needs_salvage, split_harness
from .. import controllers as CA
from .._base import _load


def _release_gone(log, rows) -> list[str]:
    """Record `worktree.removed` for every open item whose tree is gone and whose branch holds
    nothing: `scan` measured it empty (``salvageable`` False, no recorded path), it is not the
    harness's own tree and no lease holds it, so the entry has nothing left to say and would be
    reported for ever (RC-recover-cleanup). Returns the item ids released."""
    gone = [
        r
        for r in rows
        if r.kind == "orphan_worktree"
        and not r.adopted
        and not r.worktree
        and r.salvageable is False
    ]
    items = fold(log.read_all(), strict=False).items if gone else {}
    released = []
    for r in gone:
        it = items.get(r.item)
        if it is not None and it.worktree and it.lease is None and not it.terminal:
            record_item_removed(log, it)
            released.append(r.item)
    return released


def _apply_stop_reason(rows) -> str:
    """First structured not-run cause, rather than guessing from human-readable notes."""
    return next((r.get("stop_reason", "") for r in rows if r.get("paused")), "")


def _operator_actions(actions) -> dict:
    """Machine-readable per-item decisions carried by the shared guarded plan."""
    return {
        a.item: a.evidence["operator_action"] for a in actions if "operator_action" in a.evidence
    }


def _operator_rows(rows) -> dict:
    """`_operator_actions` over plan rows already rendered as dicts."""
    return {
        r["item"]: r["evidence"]["operator_action"]
        for r in rows
        if "operator_action" in r["evidence"]
    }


def _skipped(rows) -> list:
    """The rows of an apply that were skipped as not the caller's lane."""
    return [r for r in rows if r.get("skipped")]


def _recover_clock(clock=None):
    """Select the caller's clock, preserving the established default when omitted."""
    return CLOCK if clock is None else clock


def _scoped(log, cfg, st, agent, actions, owners=""):
    """``(kept, skipped)``: the actions the caller may apply under ``owners`` (else the knob), and
    the lane-bound ones it may not, each with why (HYB-recover-apply-own-only)."""
    known, mine = CA.standing(cfg, log)
    return RS.partition(
        actions,
        log=log,
        cfg=cfg,
        st=st,
        harness=RTR.current_harness(cfg) or CA.caller_harness(cfg, log),
        known=known,
        controller=mine,
        asked=owners,
    )


def _guarded_expiry(repo, log, cfg, st, swept, agent, *, status=None, clock=None, owners=""):
    """Prepare plain apply expiry under the configured limits and real stop conditions."""
    clock = _recover_clock(clock)
    evidence = SR.guard_evidence(log)  # one snapshot for the whole pass (B508bbe50f6)
    facts = RP.Facts(
        recoveries=tuple(plain(r) for r in swept),
        dead=(),
        jobs=(),
        queue=(),
        attempts=SR.attempt_counts(log, guard_evidence=evidence),
        kill_switch=SR.kill_switch(
            repo, cfg, log, clock=_recover_clock(clock), guard_evidence=evidence
        ),
    )
    limits = RP.Limits(
        max_attempts=cfg.recover.max_attempts,
        abandon_stale_behind=cfg.recover.abandon_stale_behind,
    )
    actions = SR.constrain_actions(
        SR.operator_plan(
            RP.triage(facts, _recover_clock(clock).wall(), limits, allow_abandon=False),
            log,
            cfg,
            agent,
            state=st,
            guard_evidence=evidence,
            clock=_recover_clock(clock),
        ),
        cfg,
        repo,
    )
    # Keep plain apply's historical scope: clean expired leases only. Never substitute a
    # different activity (stale-backlog abandonment, proposal, queue or gate repair).
    safe_expiry = [
        a for a in actions if a.cls == RP.SAFE_AUTO and a.evidence.get("effect") == "expire"
    ]
    safe_expiry, skipped = _scoped(log, cfg, st, agent, safe_expiry, owners)
    SR.fence_actions(repo, st, safe_expiry, swept)
    status = {} if status is None else status
    status.setdefault("paused", False)
    status.setdefault("stop_reason", "")
    status.setdefault("coordination", "")
    reason = SR._global_stop_reason(repo, cfg, log, clock=clock)
    if reason:
        status.update({"paused": True, "stop_reason": reason})
        return reason, RS.rows(skipped), [], [a.as_dict() for a in actions]
    released = []

    def release():
        released.extend(_release_gone(log, swept))

    rows = SR.apply(
        repo,
        log,
        agent,
        safe_expiry,
        cfg=cfg,
        status=status,
        after_effects=release if cfg.recover.auto == "safe" else None,
        clock=_recover_clock(clock),
    )
    return "", [*RS.rows(skipped), *rows], released, [a.as_dict() for a in actions]


def _sweep_outcome(found, harness, data: dict[str, Any]) -> O.Outcome:
    """Render the plain sweep/failure outcome after guarded effects have finished."""
    if data.get("cleanup_error"):
        return O.failed("recover", data["cleanup_error"], **data)
    if not found:
        said = "Nothing to recover — no expired leases, no orphan worktrees."
        return O.nothing(
            "recover", said + (f" ({harness_line(harness)})" if harness else ""), **data
        )
    failures = [r for r in data["applied_rows"] if r["note"].startswith("failed:")]
    if failures:
        return O.failed(
            "recover",
            f"{len(failures)} recovery step(s) failed while applying: "
            + "; ".join(f"{r['item']}: {r['note']}" for r in failures[:4]),
            **data,
        )
    return O.ok("recover", **data)


def _sweep_view(
    repo: Path, item: str, apply: bool, agent: str, *, clock=None, owners: str = ""
) -> O.Outcome:
    """The plain `recover` answer: the lease sweep (with ``apply``, its safe half and the release
    of stale entries) as one list."""
    log, cfg, st = _load(repo, agent)
    # A plain view is a READ first: never call sweep(apply=True) before its config has
    # authorised the effect. The guarded SR.apply path owns any actual expiry/resume.
    source = L.scan if apply else L.sweep
    swept = [r for r in source(log, cfg, repo, state=st) if not item or r.item == item]
    # the harness's own clean trees are one line, not an entry each (RC-recover-cleanup)
    found, harness = split_harness(swept)
    released: list[str] = []
    applied_rows: list[dict] = []
    plan_actions = []
    paused_reason = ""
    stop_status = {}
    if apply and found:
        paused_reason, applied_rows, released, plan_actions = _guarded_expiry(
            repo,
            log,
            cfg,
            st,
            swept,
            agent,
            status=stop_status,
            clock=_recover_clock(clock),
            owners=owners,
        )
        paused_reason = paused_reason or (
            stop_status["stop_reason"]
            if stop_status["paused"]
            else _apply_stop_reason(applied_rows)
        )
        if paused_reason and not any(r["note"].startswith("failed:") for r in applied_rows):
            return O.refused(
                "recover",
                f"{paused_reason}; remaining safe effects were not run. The plan remains visible: "
                "`ddflow recover --all --plan`.",
                paused=True,
                applied=apply,
                applied_rows=applied_rows,
                skipped=_skipped(applied_rows),
                coordination=stop_status["coordination"],
                plan_actions=plan_actions,
                operator_actions=_operator_rows(plan_actions),
                stop_reason=paused_reason,
            )
    # Every entry a person must look at before ddflow acts: a tree git could not
    # measure and a RUNNING item nobody holds count too (B3f8c406fea, Be0d308babd). A
    # tree clean of dirty files whose branch holds unmerged commits is NOT here: it is
    # auto-released/resumed, never parked (B4e7c440b3d).
    salvageable = [r for r in found if needs_salvage(r)]
    operator_actions = _operator_rows(plan_actions)
    data: dict[str, Any] = {
        "found": [absolutise(repo, plain(r)) for r in found],
        "count": len(found),
        "salvageable": len(salvageable),
        "applied": apply,
        "paused": bool(paused_reason),
        "stop_reason": paused_reason or stop_status.get("stop_reason", ""),
        "cleanup_error": stop_status.get("cleanup_error", ""),
        "harness": harness,
        "released": released,
        "applied_rows": applied_rows,
        "skipped": _skipped(applied_rows),
        "plan_actions": plan_actions,
        "operator_actions": operator_actions,
        "_render": {"found": found, "salvageable": salvageable, "harness": harness},
    }
    return _sweep_outcome(found, harness, data)


def _plan_recovery(
    repo, cfg, log, facts, actions, recoveries, salvageable, why_items: str, *, clock=None
) -> O.Outcome:
    """Render an already measured plan, with the same operator and stop evidence."""
    data = {
        "found": [a.as_dict() for a in actions],
        "count": len(actions),
        "classes": {c: sum(1 for a in actions if a.cls == c) for c in RP.CLASSES},
        "salvageable": len(salvageable),
        "applied": False,
        "paused": facts.kill_switch,
        "stop_reason": SR.stop_reason(repo, cfg, log, clock=_recover_clock(clock)),
        "operator_actions": _operator_actions(actions),
        "_render": {"plan": True, "actions": actions, "recoveries": recoveries},
    }
    if not actions:
        return O.nothing("recover", f"Nothing to recover — no {why_items}.", **data)
    return O.ok("recover", **data)


def _recovery_facts(repo, item, log, cfg, st, *, clock=None, view: bool = False, evidence=None):
    """Collect plan inputs once from the already-loaded repository context."""
    recoveries = [
        r for r in L.scan(log, cfg, repo, state=st, view=view) if not item or r.item == item
    ]
    dead = [plain(m) for m in RUN.dead_runs(repo, item)]
    jobs = [r for r in SR.job_rows(st, JOBS) if not item or r["item"] == item]
    queue = [
        e.item for e in MQ.entries(repo) if e.state == MQ.RUNNING and (not item or e.item == item)
    ]
    facts = RP.Facts(
        recoveries=tuple(plain(r) for r in recoveries),
        dead=tuple(dead),
        jobs=tuple(jobs),
        queue=tuple(queue),
        attempts=SR.attempt_counts(log, guard_evidence=evidence),
        kill_switch=SR.kill_switch(
            repo, cfg, log, clock=_recover_clock(clock), guard_evidence=evidence
        ),
    )
    return facts, recoveries


def plan_actions(repo, log, cfg, st, agent, *, item: str = "", clock=None, view: bool = False):
    """``(facts, recoveries, actions)``: the recovery triage over an already folded log, the
    one `recover --plan` and `delta` both read. Changes nothing. ``view`` bounds the git work
    per tree (`[lease].scan_view_trees_max`), for a read that will never act on the rows."""
    evidence = SR.guard_evidence(log)  # one snapshot for the whole pass (B508bbe50f6)
    facts, recoveries = _recovery_facts(
        repo, item, log, cfg, st, clock=clock, view=view, evidence=evidence
    )
    limits = RP.Limits(
        max_attempts=cfg.recover.max_attempts,
        abandon_stale_behind=cfg.recover.abandon_stale_behind,
    )
    actions = SR.constrain_actions(
        SR.operator_plan(
            RP.triage(facts, _recover_clock(clock).wall(), limits),
            log,
            cfg,
            agent,
            state=st,
            guard_evidence=evidence,
            clock=_recover_clock(clock),
        ),
        cfg,
        repo,
    )
    return facts, recoveries, actions


def _apply_result(data: dict[str, Any], global_pause: bool, stop_reason: str):
    """Select failed/refused/ok from the completed apply result and its real causes."""
    failures = [r for r in data["applied_rows"] if r["note"].startswith("failed:")]
    if global_pause and stop_reason and not failures:
        return O.refused(
            "recover",
            f"{stop_reason}; remaining recovery effects were not run. "
            "The plan remains visible: `ddflow recover --all --plan`.",
            **data,
        )
    if failures:
        return O.failed(
            "recover",
            f"{len(failures)} recovery step(s) failed while applying: "
            + "; ".join(f"{r['item']}: {r['note']}" for r in failures[:4]),
            **data,
        )
    return O.ok("recover", **data)


def _apply_recovery(
    repo,
    log,
    cfg,
    agent,
    apply,
    facts,
    actions,
    report_rows,
    *,
    clock=None,
    scope=(None, ""),
):
    """Render the guarded reporting apply result and preserve stop/cleanup statuses."""
    recoveries, salvageable, why_items = report_rows
    if not (facts.recoveries or facts.dead or facts.jobs or facts.queue):
        return O.nothing("recover", f"Nothing to recover — no {why_items}.")
    if apply and facts.kill_switch:
        stop_reason = SR.stop_reason(repo, cfg, log, clock=_recover_clock(clock))
        return O.refused(
            "recover",
            f"{stop_reason}; nothing ran. The plan stays visible: `ddflow recover --all --plan`.",
            paused=True,
            applied_rows=[],
            plan_actions=[a.as_dict() for a in actions],
            operator_actions=_operator_actions(actions),
            stop_reason=stop_reason,
        )
    stop_status: dict[str, Any] = {}
    stop_reason = ""
    applied_rows = []
    if apply:
        mine, skipped = _scoped(log, cfg, scope[0], agent, actions, scope[1])
        applied_rows = SR.apply(
            repo, log, agent, mine, cfg=cfg, status=stop_status, clock=_recover_clock(clock)
        )
        applied_rows = [*RS.rows(skipped), *applied_rows]
        stop_reason = stop_status["stop_reason"] or _apply_stop_reason(applied_rows)
    data: dict[str, Any] = {
        "found": [absolutise(repo, plain(r)) for r in recoveries],
        "count": len(recoveries),
        "salvageable": len(salvageable),
        "applied": apply,
        "plan_actions": [a.as_dict() for a in actions],
        "operator_actions": _operator_actions(actions),
        "applied_rows": applied_rows,
        "skipped": _skipped(applied_rows),
        "paused": facts.kill_switch or stop_status.get("paused", False),
        "stop_reason": stop_reason,
        "coordination": stop_status.get("coordination", ""),
        "_render": {"found": recoveries, "salvageable": salvageable, "applied_rows": applied_rows},
    }
    return _apply_result(data, facts.kill_switch or stop_status.get("paused", False), stop_reason)


def recover(
    repo: Path,
    *,
    item: str = "",
    apply: bool = False,
    all: bool = False,
    plan: bool = False,
    agent: str = "",
    clock=None,
    owners: str = "",
) -> O.Outcome:
    """Crashed agents' leases and orphan worktrees. Exit 2 when there is nothing.

    A worktree with uncommitted changes is reported and never touched, whatever `apply`
    says — the whole value of the sweep is that it does not destroy the work it found.

    With `all` or `plan` this is the recovery plan (DX-recovery-plan): the pure triage
    in `core.recovery_plan` runs over lease sweep AND orphaned gate-run markers,
    unended jobs and queue entries a dead integrator left running. `plan` is the
    dry run (per item: SAFE_AUTO/PROPOSE/OPERATOR, the evidence, exact commands);
    `apply` runs only SAFE_AUTO and refuses (exit 3) while the kill switch is on.
    """
    why_items = (
        "expired leases, orphan worktrees, dead gate runs, unended jobs, orphaned queue entries"
    )
    if not (all or plan):
        return _sweep_view(repo, item, apply, agent, clock=clock, owners=owners)

    log, cfg, st = _load(repo, agent)
    facts, recoveries, actions = plan_actions(repo, log, cfg, st, agent, item=item, clock=clock)
    # Observe-only fences for effects; constructing them never performs a recovery action.
    SR.fence_actions(repo, st, actions, recoveries)
    salvageable = [r for r in recoveries if needs_salvage(r)]
    if plan:
        return _plan_recovery(
            repo, cfg, log, facts, actions, recoveries, salvageable, why_items, clock=clock
        )
    return _apply_recovery(
        repo,
        log,
        cfg,
        agent,
        apply,
        facts,
        actions,
        (recoveries, salvageable, why_items),
        clock=clock,
        scope=(st, owners),
    )
