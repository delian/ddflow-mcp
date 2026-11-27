"""Apply the SAFE_AUTO half of a recovery plan, and gather the facts it triages
(DX-recovery-plan, orphan-recovery.md research sections 3.2, 3.6 and 3.7).

``core.recovery_plan`` is the pure brain; this module is the hands. It

* gathers the measured rows the triage consumes (the lease sweep's recoveries, the
  orphaned gate-run markers, the unended jobs, the queue entries left running) --
  reusing the very same measures `doctor` and `scan` read, never a second detector;
* applies only SAFE_AUTO actions, each under the recovery flock, re-checking its own
  precondition immediately before acting (time-of-check gap);
* counts each attempt once per exact lease-event identity, across `recovery.resumed`
  and legacy `lease.expired` evidence, without advancing old grace deadlines;
* refuses global effects when `[recover].enabled = false`, `.ddflow/local/recovery.stop`
  exists, or bounded progressless attempts open the circuit. Plans remain readable,
  and `stop_reason` distinguishes each cause.

All the I/O in one place; everything irreversible is an event append with a
deterministic key (`L.expire` and `job.ended` already behave that way: folding twice is
a no-op).
"""

from __future__ import annotations

import contextlib
import importlib
import re
from dataclasses import replace
from pathlib import Path

from ..adapters import lifecycle_abandon as abandon_port
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..config import Config
from ..core import recovery_plan as RP
from ..core.clock import iso_at
from ..core.handlers.recovery import merge_legacy_attempts, resumed_at
from ..core.model import fold
from ..core.records import GATE_OUTCOMES
from ..infra import fsio
from ..infra import worktree as W
from ..infra.log import EventLog
from ..services import leases as L
from ..services import mergequeue as MQ
from ..services import treefence as TF
from ..services.leases.common import _wall_now
from ..services.leases.common import record_expiry_attempt as _record_expiry_attempt
from ..services.leases.common import record_resume as _record_resume
from ..services.leases.lifecycle import _drain_remote_drops
from ..services.leases.model import LeaseError

#: Marker file that stops `recover --apply` from running anything (plan stays dry).
KILL_SWITCH = "recovery.stop"

#: The recovery flock, one pass at a time. The kernel frees it with its holder, so a
#: crashed pass never wedges the next one (the merge-queue integrator lock is the model).
LOCK = "recovery.lock"


def local_dir(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local"


def kill_switch_path(repo: Path) -> Path:
    return local_dir(repo) / KILL_SWITCH


def _emergency_stop_reason(repo, cfg) -> str:
    """Cheap global disable/marker probe, done without reading event history."""
    rc = _config(repo, cfg).recover
    if not rc.enabled:
        return "recover.enabled=false"
    if kill_switch_path(repo).exists():
        return "recovery.stop present in .ddflow/local"
    return ""


def _global_stop_reason(repo: Path, cfg=None, log=None, *, clock: Clock | None = None) -> str:
    """Only a global emergency/circuit stop, not a proposal or operator action mode."""
    if reason := _emergency_stop_reason(repo, cfg):
        return reason
    log = log if log is not None else EventLog(repo, cache_writes=False)
    if breaker_open(log, cfg, evidence=_guard_evidence(log), clock=clock):
        return "circuit-breaker open"
    return ""


def _mode_stop_reason(repo, cfg) -> str:
    """Explain a deliberate non-auto mode without making it a global emergency."""
    mode = _config(repo, cfg).recover.auto
    if mode == "safe":
        return ""
    return f'recover.auto="{mode}" (actions shown, no automatic effects applied)'


def stop_reason(repo: Path, cfg=None, log=None, *, clock: Clock | None = None) -> str:
    """Cause for withheld automatic effects, whether global or deliberate non-auto mode."""
    return _global_stop_reason(repo, cfg, log, clock=clock) or _mode_stop_reason(repo, cfg)


def kill_switch(repo: Path, cfg=None, log=None, *, clock: Clock | None = None) -> bool:
    """Is any global emergency brake or recovery circuit open? Read per pass/apply."""
    return bool(_global_stop_reason(repo, cfg, log, clock=clock))


def _attempts(events) -> dict[str, dict[str, float | None]]:
    """Fold once, then merge legacy identity without repeating the domain fold."""
    return merge_legacy_attempts(fold(events, strict=False), events)


def attempt_counts(log) -> dict[str, int]:
    """item -> unique recovery effects. Unrelated jobs and duplicate applies count zero."""
    return {item: len(events) for item, events in _attempts(log.read_all()).items()}


def record_resume(log, item: str, lease_event: str, *, clock: Clock | None = None) -> bool:
    """Record one recovery effect through the caller's clock port, or the default."""
    return _record_resume(log, item, lease_event, clock=clock)


def _guard_evidence(log):
    """Cache parsed evidence by log mark, never a time-sensitive stop/health verdict."""
    mark = log.mark()
    cached = getattr(log, "_recovery_guard_evidence", None)
    if cached is not None and cached[0] == mark:
        return cached[1]
    events = log.read_all()
    evidence = (_attempts(events), _progress_index(events))
    log._recovery_guard_evidence = (mark, evidence)
    return evidence


def guard_facts(
    log, cfg, *, now: float | None = None, evidence=None, clock: Clock | None = None
) -> dict:
    """Evaluate one shared evidence fold in O(events + unique attempts).

    Missing time metadata requires review; it is neither a durable failed attempt nor
    evidence that the recovered item is healthy. Timed-out attempts age out by deadline.
    """
    if evidence is None:
        events = log.read_all()
        evidence = (_attempts(events), _progress_index(events))
    entries, progress = evidence
    now = _wall_now(clock if clock is not None else CLOCK) if now is None else now
    configured = _config(log.root, cfg).recover
    undated_items = sorted(
        item for item, rows in entries.items() if any(at is None for at in rows.values())
    )
    failed = 0
    for item, resumes in entries.items():
        for _attempt, at in resumes.items():
            if at is None:
                continue
            deadline = at + configured.grace_s
            if now < deadline or deadline < now - configured.breaker_window_s:
                continue
            if not _has_progress(progress, item, at, configured.grace_s):
                failed += 1
    return {
        "attempts": {item: len(events) for item, events in entries.items()},
        "breaker_open": (
            configured.breaker_failures > 0
            and configured.breaker_window_s > 0
            and failed >= configured.breaker_failures
        ),
        "undated": bool(undated_items),
        "undated_items": undated_items,
    }


def _progress_index(events) -> dict[str, list[float]]:
    """Parse relevant progress evidence once, indexed by its item."""
    # Could not run is not a gate verdict and never proves post-attempt progress
    # (especially when produced by this recovery sweep). Other outcomes record a result,
    # not a claim that the item is healthy or that its lanes passed.
    kinds = {f"gate.{outcome}" for outcome in GATE_OUTCOMES if outcome != "unavailable"} | {
        "worktree.merged",
        "branch.synced",
    }
    result = {}
    for event in events:
        if event.kind not in kinds or (at := resumed_at(event)) is None:
            continue
        result.setdefault(event.subject, []).append(at)
    return result


def _has_progress(
    progress: dict[str, list[float]], item: str, started: float | None, grace: int
) -> bool:
    """Whether a gate outcome, merge or branch sync falls inside the allowed grace."""
    if started is None:
        return False
    deadline = started + grace
    return any(started <= at <= deadline for at in progress.get(item, []))


def breaker_open(
    log, cfg, *, now: float | None = None, evidence=None, clock: Clock | None = None
) -> bool:
    """Whether confirmed progressless attempts open the circuit at the current time."""
    return bool(guard_facts(log, cfg, now=now, evidence=evidence, clock=clock)["breaker_open"])


def constrain_actions(actions, cfg, repo):
    """Allow automatic effects only for 'safe'; every other non-auto mode is shown only."""
    mode = _config(repo, cfg).recover.auto
    if mode == "safe":
        return list(actions)
    cls = RP.PROPOSE if mode == "propose" else RP.OPERATOR
    return [replace(a, cls=cls) if a.cls == RP.SAFE_AUTO else a for a in actions]


@contextlib.contextmanager
def pass_lock(repo: Path):
    """Hold the recovery flock or yield False (another pass holds it)."""
    d = local_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(fsio.file_lock(d / LOCK, 0))
        except fsio.LockTimeout:
            yield False
            return
        yield True


def job_rows(st, jobs) -> list[dict]:
    """Unended jobs whose process already made its answer known, as plain rows."""
    out = []
    for j in st.jobs.values():
        if j.ended_at:
            continue
        s = jobs.status(j)
        if s.state in ("exited", "gone"):
            out.append({"id": j.id, "item": j.item, "state": s.state, "exit_code": s.exit_code})
    return out


def apply(
    repo: Path,
    log,
    agent: str,
    actions,
    cfg=None,
    *,
    status=None,
    after_effects=None,
    clock: Clock | None = None,
) -> list[dict]:
    """Run each SAFE_AUTO action, once, under the flock; PROPOSE/OPERATOR are shown only.

    Returns one row per action, IN INPUT ORDER: ``applied`` True/False and what was recorded. An action
    whose precondition no longer holds (already expired, job already ended, the queue
    entry moved) is applied=False with its reason, never an error: folding twice is a
    no-op by the doc's design, so re-applying is the expected and safe outcome.

    The kill switch is read again under the flock, immediately before acting: the
    operator can pull the brake after the caller's own pre-check, and the pointer check
    is cheap enough to mean it."""
    # Tree repairs come AFTER lease/commit effects. Their own config writes must not make a
    # later fenced action look externally changed. Execution priority does NOT change the
    # public result contract: each result remains at the supplied action's original index.
    ordered = sorted(
        enumerate(constrain_actions(actions, cfg, repo)),
        key=lambda pair: pair[1].evidence.get("effect") == "repair_base_ref",
    )
    results = []
    status = {} if status is None else status
    status.clear()
    emergency = _emergency_stop_reason(repo, cfg)
    status.update(
        {
            "paused": bool(emergency),
            "stop_reason": emergency or _mode_stop_reason(repo, cfg),
            "coordination": "",
        }
    )
    with pass_lock(repo) as lock:
        if not lock:
            reason = "another recovery pass holds the flock; nothing ran here"
            status.update({"paused": True, "stop_reason": reason, "coordination": "flock_busy"})
            return [
                {
                    "item": a.item,
                    "applied": False,
                    "note": reason,
                    "paused": True,
                    "stop_reason": reason,
                    "coordination": "flock_busy",
                }
                for a in actions
            ]
        paused_reason = ""
        attempted = False
        for executed, (position, a) in enumerate(ordered):
            if a.cls != RP.SAFE_AUTO:
                results.append(
                    (
                        position,
                        {
                            "item": a.item,
                            "applied": False,
                            "note": f"{a.cls} is shown only (no effect is applied)",
                        },
                    )
                )
                continue
            if kill_switch(repo, cfg, log, clock=clock):
                paused_reason = stop_reason(repo, cfg, log, clock=clock) or (
                    "recovery stop observed; current cause requires inspection"
                )
                status.update({"paused": True, "stop_reason": paused_reason})
                note = (
                    "the kill switch was pulled mid-pass"
                    if attempted
                    else "the kill switch is on: nothing ran"
                )
                for index, x in ordered[executed:]:
                    results.append(
                        (
                            index,
                            {
                                "item": x.item,
                                "applied": False,
                                "note": note,
                                "paused": True,
                                "stop_reason": paused_reason,
                            },
                        )
                    )
                break
            try:
                attempted = True
                results.append((position, _one_safe(repo, log, agent, a, L, MQ, cfg, clock=clock)))
            except Exception as e:  # one bad step must not sink the pass
                results.append(
                    (position, {"item": a.item, "applied": False, "note": f"failed: {e!r}"})
                )
        if after_effects is not None and not paused_reason:
            if kill_switch(repo, cfg, log, clock=clock):
                paused_reason = stop_reason(repo, cfg, log, clock=clock) or (
                    "recovery stop observed; current cause requires inspection"
                )
                status.update({"paused": True, "stop_reason": paused_reason})
            else:
                try:
                    after_effects()
                    status["cleanup_recorded"] = True
                except (OSError, ValueError, LeaseError) as error:
                    status["cleanup_error"] = f"failed: gone-orphan cleanup failed: {error!r}"
    return [row for _position, row in sorted(results)]


def fence_actions(repo: Path, st, actions, recoveries) -> None:
    """Bind lease/tree effects to the exact measurements that authorised them.

    ``recoveries`` and ``st`` are the same snapshot the plan was triaged from. The fence is
    data, not a capability: ``apply`` proves every field again under the log's append lock.
    """
    rows = {r.item: r for r in recoveries}
    for action in actions:
        if action.evidence.get("effect") not in ("expire", "abandon_stale_backlog"):
            continue
        rec = rows.get(action.item)
        if rec is None:
            continue
        it = st.items.get(rec.item)
        action.evidence["fence"] = {
            **TF.claim_snapshot(it.lease if it is not None else None),
            **TF.tree_evidence(rec),
        }


def _config(repo: Path, cfg):
    if cfg is not None:
        return cfg
    return Config.load(repo)


def _lease_fence_problem(log, lease, expected, cfg) -> str:
    """Compare the current claim with the exact claim the recovery scan measured."""
    if changed := TF.claim_mismatch(lease, expected, CLOCK.wall(), cfg.lease.grace_s):
        return changed
    if lease is not None and L.foreign(lease, log.clone_id(create=False)):
        return "claim changed or is foreign: its tree cannot be measured safely here"
    return ""


def _fence_problem(repo: Path, log, a, cfg, *, st) -> str:
    """Why the original lease/tree measurement no longer authorises this effect.

    The caller holds ``log.transaction()`` for this check and its effect. A missing fence,
    an unknown owner, a live/renewed/different lease, an adopted/foreign tree, or an
    unmeasurable/changed tree all fail closed. ``None`` is never read as clean.
    """
    expected = a.evidence.get("fence")
    required = {
        "lease_event",
        "holder",
        "renewed_at",
        "worktree",
        "adopted",
        "dirty_files",
        "unmerged_commits",
        "behind",
        "code_behind",
        "head",
        "dirty_digest",
    }
    if not isinstance(expected, dict) or not required <= expected.keys():
        return "stale action has no complete claim/tree fence; rescan instead of expiring"
    it = st.items.get(a.item)
    if it is None:
        return "item changed since the recovery scan: it no longer exists"
    lease = it.lease
    if changed := _lease_fence_problem(log, lease, expected, cfg):
        return changed
    kind = "expired_lease" if lease is not None else "orphan_worktree"
    rec = L.Recovery(
        it.id,
        lease.holder if lease is not None else "(none)",
        kind,
        (lease.worktree if lease is not None else "") or it.worktree,
        branch=(lease.branch if lease is not None else it.branch) or it.branch,
        adopted=it.adopted,
    )
    L._measure(rec, repo, cfg, capture_fence=True)
    return TF.tree_mismatch(
        rec, expected, check_drift=a.evidence.get("effect") == "abandon_stale_backlog"
    )


def _decision_state(log):
    """Preserve the verified mark while merging legacy/new attempt evidence."""
    mark = log.mark()
    state = L._fold(log)
    state._recovery_log_mark = mark
    state._recovery_attempt_evidence = merge_legacy_attempts(state, log.read_all())
    return state


def _attempt_stop(
    log, item: str, cfg, agent: str, *, state=None, evidence=None, clock: Clock | None = None
) -> dict:
    """Evaluate a bounded review from the same merged evidence as attempt_counts."""
    recover = _config(log.root, cfg).recover
    if evidence is None and state is not None:
        evidence = getattr(state, "_recovery_attempt_evidence", None)
    if evidence is None:
        evidence = _attempts(log.read_all())
    rows = evidence.get(item, {})
    attempts = len(rows)
    limit = recover.max_attempts
    if any(at is None for at in rows.values()):
        kind = "undated_evidence_review"
        note = f"undated recovery evidence for {item}; operator review is required"
        next_action = f"ddflow recover {item} --all --plan"
        deadline = _wall_now(clock if clock is not None else CLOCK)
    else:
        if attempts < limit:
            return {}
        kind = "resume_decision"
        note = (
            f"attempt cap {limit} reached ({attempts}/{limit}); "
            "operator decision required before any further expiry"
        )
        next_action = f"ddflow claim {item} --approval request"
        last_attempt = max(
            (at for at in rows.values() if at is not None),
            default=_wall_now(clock if clock is not None else CLOCK),
        )
        deadline = last_attempt + recover.grace_s
    return {
        "note": note,
        "cls": RP.OPERATOR,
        "operator_action": {
            "kind": kind,
            "resumer": agent or "operator",
            "next_action": next_action,
            "deadline": iso_at(deadline),
            "retry_budget": 0,
            "attempts": attempts,
            "max_attempts": limit,
        },
    }


def operator_plan(actions, log, cfg, agent: str, *, state=None, clock: Clock | None = None):
    """Share cap/undated operator outcomes across plan and apply, without effects."""
    evidence = getattr(state, "_recovery_attempt_evidence", None) if state is not None else None
    if evidence is None:
        evidence = _attempts(log.read_all())
    out = []
    for action in actions:
        is_cap = action.evidence.get("effect") == "block" and "cap" in action.evidence
        effect = action.evidence.get("effect")
        if effect not in ("expire", "resume") and not is_cap:
            out.append(action)
            continue
        blocked = _attempt_stop(
            log, action.item, cfg, agent, state=state, evidence=evidence, clock=clock
        )
        if not blocked or (
            effect == "resume" and blocked["operator_action"]["kind"] != "undated_evidence_review"
        ):
            out.append(action)
            continue
        detail = blocked["operator_action"]
        out.append(
            replace(
                action,
                cls=RP.OPERATOR,
                command=detail["next_action"],
                reason=blocked["note"],
                evidence={**action.evidence, "operator_action": detail},
            )
        )
    return out


def _expire(repo: Path, log, a, cfg, agent: str = "", *, clock: Clock | None = None) -> dict:
    """Expire only the exact expired lease and unchanged tree named by the plan."""
    config = _config(repo, cfg)
    with log.decide_then_append(lambda: _decision_state(log)) as snapshot:
        if changed := _fence_problem(repo, log, a, config, st=snapshot):
            return {"item": a.item, "applied": False, "note": changed}
        if blocked := _attempt_stop(log, a.item, cfg, agent, state=snapshot, clock=clock):
            return {"item": a.item, "applied": False, **blocked}
        already_expired = bool(snapshot.items[a.item].lease.expired_at)
        try:
            recorded = L.expire(
                log,
                a.item,
                reason="recovery-plan sweep: clean tree",
                verified_state=snapshot,
            )
        except LeaseError as error:
            item = snapshot.items.get(a.item)
            partially_expired = bool(item and item.lease and item.lease.expired_at)
            changed_mark = getattr(snapshot, "_recovery_log_mark", None) != log.mark()
            if (
                "verified_state needs its owning transaction and matching ledger mark"
                not in str(error)
                or partially_expired
                or not changed_mark
            ):
                raise
            return {
                "item": a.item,
                "applied": False,
                "note": "ledger changed before expiry; the current claim was left untouched",
            }
    if recorded:
        try:
            if lease := snapshot.items[a.item].lease:
                _record_expiry_attempt(
                    log, a.item, lease.event, clock=clock, fresh_expiry=not already_expired
                )
            _drain_remote_drops(log, snapshot)
        except (OSError, ValueError, LeaseError) as error:
            # Expiry is already durable; do not discard that principal effect because a
            # later resume marker or cleanup failed. The failure is still operator-visible.
            return {
                "item": a.item,
                "applied": True,
                "note": f"failed: expiry committed; follow-up bookkeeping failed: {error!r}",
            }
    else:
        _drain_remote_drops(log, snapshot)
    return {
        "item": a.item,
        "applied": bool(recorded),
        "note": a.reason if recorded else "an expiry is already recorded",
    }


def _one_safe(repo, log, agent, a, L, MQ, cfg=None, *, clock: Clock | None = None) -> dict:
    """One action under the flock, its own precondition re-checked immediately before it
    acts. PROPOSE/OPERATOR come back shown-only; an unexpected step reports, never sinks."""
    if a.cls != "safe_auto":
        return {"item": a.item, "applied": False, "note": f"{a.cls} is shown only"}
    if a.evidence.get("effect") == "expire":
        return _expire(repo, log, a, cfg, agent, clock=clock)
    if a.evidence.get("effect") == "record_unavailable":
        GA = importlib.import_module("ddflow.api.gates")
        swept = GA.sweep_dead_runs(repo, agent, a.item)
        return {
            "item": a.item,
            "applied": bool(swept),
            "note": f"{a.evidence.get('gate')} unavailable recorded"
            if swept
            else f"{a.evidence.get('gate')}: nothing owed since the run began",
        }
    if a.evidence.get("effect") == "job_end":
        JAPI = importlib.import_module("ddflow.api.jobs")
        out = JAPI.job_end(repo, job=a.evidence.get("job", ""), agent=agent)
        return {"item": a.item, "applied": out.exit == 0, "note": out.reason}
    if a.evidence.get("effect") == "requeue":
        return _requeue(repo, agent, a, MQ)
    if a.evidence.get("effect") == "repair_base_ref":
        return _repair_base_ref(repo, a)
    if a.evidence.get("effect") == "abandon_stale_backlog":
        return _abandon_stale_backlog(repo, log, agent, a, cfg)
    return {
        "item": a.item,
        "applied": False,
        "note": f"unknown effect {a.evidence.get('effect')!r}",
    }


def _repair_base_ref(repo: Path, a) -> dict:
    """Reset a worktree's own `.ddflow/config.toml` `base_ref = "--flag"` to the default
    (``base_ref = ""`` = auto-detect). Targets the single base_ref line and nothing else,
    so it is idempotent and never touches a comment or another section."""
    worktree = a.evidence.get("worktree", "")
    path = (W.load_path(repo, worktree) / ".ddflow" / "config.toml") if worktree else None
    if not path or not path.exists():
        return {
            "item": a.item,
            "applied": False,
            "note": "its worktree has no local config to repair",
        }
    try:
        text = path.read_text("utf-8")
        new, n = re.subn(
            r'^(\s*base_ref\s*=\s*)["\'][^"\']*["\'](\s*(?:#.*)?)$',
            r'\1""\2',
            text,
            count=1,
            flags=re.M,
        )
        if n == 0:
            return {"item": a.item, "applied": False, "note": "no base_ref line to repair"}
        fsio.atomic_write(path, new, encoding="utf-8")
        return {"item": a.item, "applied": True, "note": a.reason}
    except Exception as e:
        return {"item": a.item, "applied": False, "note": f"failed: {e!r}"}


#: Where a salvage patch is written before a stale-backlog abandon (DX-orphan-auto-abandon):
#: the record that dirty uncommitted work was preserved before the tree is disposed.
SALVAGE_DIR = "salvage"


def _salvage_dirty_diff(repo: Path, item: str, wt) -> Path | None:
    """Export ``wt``'s uncommitted tracked changes to ``.ddflow/local/salvage/<id>.dirty.patch``.

    Returns the path written, or None when there was nothing to export (clean tree, gone
    tree, or git could not answer). Nothing written is "nothing to export", never "clean":
    an export that failed is still reported as None, and the abandon still runs -- a tree
    holding uncommitted work is KEPT by the disposal guard that follows, so the failure is
    a missed belt, not lost work.
    """
    if not wt or not wt.exists():
        return None
    r = W.git(wt, "diff", "HEAD", "--binary")
    if not r.ok or not r.out.strip():
        return None
    patch = local_dir(repo) / SALVAGE_DIR / f"{item}.dirty.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    fsio.atomic_write(patch, r.out, encoding="utf-8")
    return patch


def _abandon_result(out, item: str, patch: Path | None) -> dict:
    """Turn an existing abandon outcome into the recovery result, including its disposal."""
    if out.exit != 0:
        return {"item": item, "applied": False, "note": f"abandon refused: {out.reason}"}
    note = "abandoned (stale-backlog)"
    if patch is not None:
        note += f"; dirty diff exported to {patch}"
    return {"item": item, "applied": True, "note": note}


def _abandon_with_patch(repo: Path, agent: str, a, patch: Path | None) -> dict:
    """Settle an already-exported stale-backlog item through the existing guarded abandon."""
    out = abandon_port.abandon(repo, a.item, reason="stale-backlog", agent=agent)
    return _abandon_result(out, a.item, patch)


def _abandon_now(repo: Path, agent: str, a) -> dict:
    """Export the dirty diff, then run the existing guarded abandon operation."""
    wt = W.load_path(repo, a.evidence.get("worktree", "")) if a.evidence.get("worktree") else None
    patch = _salvage_dirty_diff(repo, a.item, wt)
    return _abandon_with_patch(repo, agent, a, patch)


def _abandon_stale_backlog(repo: Path, log, agent: str, a, cfg) -> dict:
    """Revalidate the stale measurement, then abandon that same stale-backlog state.

    The append lock spans measurement, one export and settlement. The final measurement is
    immediately adjacent to settlement: there is no second export in between to reopen the
    check/effect gap or silently delete a live peer's newly committed state.
    """
    if "fence" not in a.evidence and a.item not in L._fold(log).items:
        # Preserve the legacy isolated-helper contract for a fake item with no owner/tree
        # record. Real logged work never takes this path: every production plan is fenced.
        return _abandon_now(repo, agent, a)
    config = _config(repo, cfg)
    with log.decide_then_append(lambda: _decision_state(log)) as snapshot:
        if changed := _fence_problem(repo, log, a, config, st=snapshot):
            return {"item": a.item, "applied": False, "note": changed}
        wt_text = a.evidence.get("worktree", "")
        wt = W.load_path(repo, wt_text) if wt_text else None
        patch = _salvage_dirty_diff(repo, a.item, wt)
        if changed := _fence_problem(repo, log, a, config, st=snapshot):
            return {"item": a.item, "applied": False, "note": changed}
        out = abandon_port.abandon(
            repo,
            a.item,
            reason="stale-backlog",
            agent=agent,
            verified_state=snapshot,
        )
    # No O(all-events) lifecycle fold or remote-process call is hidden in the outer transaction.
    _drain_remote_drops(log, snapshot)
    # The lifecycle-abandon port owns the continuation/cleanup boundary. Missing cleanup is
    # always a registration failure, never one of the selectable action semantics.
    out = abandon_port.dispose(out, snapshot)
    return _abandon_result(out, a.item, patch)


def _requeue(repo, agent, a, MQ) -> dict:
    """THIS entry only: a plan action may never requeue an entry the plan did not name
    (the whole-list requeue is the integrator's own standby, not this pass's)."""
    try:
        with MQ.integrator(repo, agent=agent) as integrator:
            taken: list[str] = []
            if integrator:
                for e in MQ.entries(repo):
                    if e.item == a.item and e.state == MQ.RUNNING:
                        e.state, e.started_at = MQ.QUEUED, 0.0
                        e.reason = "the recovery pass requeued it (integrator gone)"
                        MQ._write(repo, e)
                        taken.append(e.item)
        return {
            "item": a.item,
            "applied": bool(taken),
            "note": f"{a.item} requeued"
            if taken
            else f"{a.item} is not a running entry anymore"
            if integrator
            else "the integrator lock is held; the next integrator run takes it",
        }
    except Exception as e:  # one bad step must not sink the pass
        return {"item": a.item, "applied": False, "note": f"failed: {e!r}"}
