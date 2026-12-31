"""Recovery attempt evidence, bounded deadlines and clock-port evaluations.

The existing ``ddflow.services.recovery`` facade re-exports these helpers for its
callers. Effects and worktree fencing stay in that facade; this module owns the
read-only attempt and deadline decisions shared by recovery planning and apply.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.clock import Clock
from ..config import Config
from ..core import recovery_plan as RP
from ..core.clock import iso_at
from ..core.handlers.recovery import merge_legacy_attempts, resumed_at
from ..core.model import fold
from ..core.records import GATE_OUTCOMES
from ..services.leases.common import _wall_now
from .logview import view_events


def _config(repo: Path, cfg):
    if cfg is not None:
        return cfg
    return Config.load(repo)


def _attempts(events) -> dict[str, dict[str, float | None]]:
    """Fold once, then merge legacy identity without repeating the domain fold."""
    return merge_legacy_attempts(fold(events, strict=False), events)


def _guard_evidence(log):
    """(attempts, progress), one fold for every guard of a pass (B508bbe50f6). Cached by the
    log's mark, never a time-sensitive stop or health verdict."""
    mark = log.mark()
    cached = getattr(log, "_recovery_guard_evidence", None)
    if cached is not None and cached[0] == mark:
        return cached[1]
    events = view_events(log)
    evidence = (_attempts(events), _progress_index(events))
    log._recovery_guard_evidence = (mark, evidence)
    return evidence


def attempt_counts(log, *, guard_evidence=None) -> dict[str, int]:
    """item -> unique recovery effects. Unrelated jobs and duplicate applies count zero."""
    if guard_evidence is None:
        guard_evidence = _guard_evidence(log)
    _check_guard_evidence(guard_evidence)
    entries = guard_evidence[0]
    return {item: len(events) for item, events in entries.items()}


def _check_guard_evidence(evidence) -> None:
    if not isinstance(evidence, tuple) or len(evidence) != len(("attempts", "progress")):
        raise TypeError("guard evidence must be an (attempts, progress) tuple")


def guard_facts(
    log, cfg, *, now: float | None = None, guard_evidence=None, clock: Clock | None = None
) -> dict:
    """Evaluate one shared evidence fold in O(events + unique attempts).

    Missing time metadata requires review; it is neither a durable failed attempt nor
    evidence that the recovered item is healthy. Timed-out attempts age out by deadline.
    """
    if guard_evidence is None:
        events = log.read_all()
        guard_evidence = (_attempts(events), _progress_index(events))
    _check_guard_evidence(guard_evidence)
    entries, progress = guard_evidence
    now = _wall_now(clock if clock is not None else CLOCK) if now is None else now
    cfg = _config(log.root, cfg)
    configured = cfg.recover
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
    log, cfg, *, now: float | None = None, guard_evidence=None, clock: Clock | None = None
) -> bool:
    """Whether confirmed progressless attempts open the circuit at the current time."""
    return bool(
        guard_facts(log, cfg, now=now, guard_evidence=guard_evidence, clock=clock)["breaker_open"]
    )


def _attempt_stop(
    log,
    item: str,
    cfg,
    agent: str,
    *,
    state=None,
    attempt_evidence=None,
    clock: Clock | None = None,
) -> dict:
    """Evaluate a bounded review from the same merged evidence as attempt_counts."""
    cfg = _config(log.root, cfg)
    recover = cfg.recover
    if attempt_evidence is None and state is not None:
        attempt_evidence = getattr(state, "_recovery_attempt_evidence", None)
    if attempt_evidence is None:
        attempt_evidence = _attempts(log.read_all())
    if not isinstance(attempt_evidence, dict):
        raise TypeError("attempt evidence must be an item -> attempts dict")
    rows = attempt_evidence.get(item, {})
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


def operator_plan(
    actions, log, cfg, agent: str, *, state=None, guard_evidence=None, clock: Clock | None = None
):
    """Share cap/undated operator outcomes across plan and apply, without effects."""
    held = getattr(state, "_recovery_attempt_evidence", None) if state is not None else None
    if guard_evidence is not None:  # the pass's own snapshot, as its counts and switch read it
        _check_guard_evidence(guard_evidence)
        attempt_evidence = guard_evidence[0]
    else:
        attempt_evidence = held if held is not None else _guard_evidence(log)[0]
    out = []
    for action in actions:
        is_cap = action.evidence.get("effect") == "block" and "cap" in action.evidence
        effect = action.evidence.get("effect")
        if effect not in ("expire", "resume") and not is_cap:
            out.append(action)
            continue
        blocked = _attempt_stop(
            log,
            action.item,
            cfg,
            agent,
            state=state,
            attempt_evidence=attempt_evidence,
            clock=clock,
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
