"""Bounded tick-reservation markers and native process identity checks."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from ..infra import procowner as PO
from ..services.dispatch import actions as ACT
from .dispatch_pause import _cold_error, _pending_document


def _pending_process(log, pending: Path, resident: PO.Instance) -> tuple[str, str | None]:
    """Classify a reservation without treating unknown or foreign identity as dead."""
    material, marker_fingerprint = _pending_document(pending)
    if material is None or not material.get("reservation_id"):
        return "unknown", None
    reservation = material.get("reservation")
    if not isinstance(reservation, dict) or type(reservation.get("pid")) is not int:
        return "unknown", marker_fingerprint
    if not all(
        isinstance(reservation.get(key), str) and reservation.get(key)
        for key in ("session", "boot_id", "pidns", "start", "host")
    ):
        return "unknown", marker_fingerprint
    fields = ("session", "boot_id", "pidns", "host", "start")
    same = (
        all(reservation.get(key) == getattr(resident, key) for key in fields)
        and reservation["pid"] == resident.pid
    )
    if same:
        return "ours", marker_fingerprint
    try:
        owner = PO.Instance(
            **{
                key: reservation.get(key, "")
                for key in ("session", "boot_id", "pidns", "host", "pid", "start")
            }
        )
    except (TypeError, ValueError):
        return "unknown", marker_fingerprint
    verdict, _why = PO.verdict(owner, resident)
    return verdict, marker_fingerprint


def _reservation_for_completion(
    done_material: dict[str, Any], stream: dict[str, Any], pending: Path | None
) -> tuple[str | None, bool]:
    """Preserve a durable reservation binding, or repair a matching legacy marker."""
    binding = stream.get("_reservation_digest")
    if binding is None:
        binding = done_material.get("reservation_digest")
    if pending is None or not pending.exists():
        return binding, True
    material, actual = _pending_document(pending)
    if binding is None and isinstance(material, dict):
        if all(material.get(key) == stream.get(key) for key in ("fingerprint", "tick_id")):
            # Legacy done markers have no binding. Reconstruct only from the pending
            # marker for this exact stream, and persist it before deleting anything.
            binding = actual
    return binding, isinstance(binding, str) and binding == actual


def _delete_done_if_same(log, pending: Path, fingerprint, delete_if_same, marker_limit) -> bool:
    """Delete an exactly matching done file, retaining legacy two-argument hook ports."""
    check = inspect.signature(delete_if_same).parameters
    if "limit" in check or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in check.values()):
        return delete_if_same(pending, fingerprint, limit=marker_limit(log.root))
    return delete_if_same(pending, fingerprint)


def _configured_wait(read, action, *, kind: str, why: str, next_check_s: int, instruction: str):
    """Apply wait mode and automatic-action budgets without hiding the blocking reason."""
    cfg = read.cfg.dispatch
    mode = cfg.act.get("wait") or "auto"
    zero_budget = cfg.actions_max == 0
    if zero_budget and mode != "off":
        mode = "ask"
    state = "waiting_operator" if mode == "ask" else "wait"
    if zero_budget:
        state = "operator_unavailable"
    owner = "operator" if mode != "auto" or zero_budget else read.me or "control-session"
    blocker = dict(action.get("blocker") or {})
    blocker.update({"kind": kind, "detail": why})
    bounded = {
        **action,
        "mode": mode,
        "state": state,
        "owner": owner,
        "why": why,
        "blocker": blocker,
        "attempt_budget": int(mode != "off" and not zero_budget),
    }
    if mode == "off":
        bounded["why"] = (
            f"{bounded['why']}; automatic wait and scheduled retries are disabled by "
            "dispatch.act.wait=off; inspect manually only if you choose"
        )
        bounded["blocker"]["detail"] = bounded["why"]
        bounded.pop("question", None)
        bounded.pop("retry_after_s", None)
    else:
        bounded["question"] = f"{why}. {instruction}: {action['next_call']['cli']}"
        bounded["retry_after_s"] = next_check_s
    if zero_budget:
        bounded["why"] = f"{bounded['why']}; no automatic action budget remains"
        bounded["blocker"]["detail"] = bounded["why"]
    bounded.pop("agent_action", None)
    return bounded


def _pending_wait_action(read, stream: dict[str, Any], tools) -> dict[str, Any]:
    fingerprint = stream["fingerprint"]
    pending, _done = tools["tick_paths"](read.repo, fingerprint)
    marker = tools["pending_document"](pending)[0]
    if not isinstance(marker, dict):
        marker = {}
    owner = marker.get("reservation") if isinstance(marker.get("reservation"), dict) else {}
    who = {
        key: owner.get(key, "") for key in ("session", "boot_id", "pidns", "host", "pid", "start")
    }
    why = (
        f"pending tick reservation {fingerprint} cannot be proven finished. Inspect its reserver "
        f"before retrying; never remove/replace a live or unobservable reservation. Retry once after "
        f"{read.cfg.dispatch.next_check_s}s when provably finished or already durably acted."
    )
    evidence = [
        {
            "kind": "pending_reservation",
            "fingerprint": fingerprint,
            "reservation_id": str(marker.get("reservation_id") or ""),
            "path": str(pending),
            "reserver": who,
        }
    ]
    args = {"view": "owners"}
    cli = ACT._target("ddflow lanes owners", args, read.me, read.repo)
    return _configured_wait(
        read,
        {
            "schema": "dispatch_action@2",
            "id": f"wait:reservation:{fingerprint}",
            "verb": "wait",
            "mode": "ask",
            "state": "waiting_operator",
            "lane": "",
            "item": "",
            "owner": "operator",
            "why": why,
            "evidence": evidence,
            "actor": dict(ACT.ACTOR),
            "blocker": {"kind": "pending_reservation", "detail": why, "reserver": who},
            "question": why,
            "attempt_budget": 1,
            "retry_after_s": read.cfg.dispatch.next_check_s,
            "next_call": ACT._call(cli, "ddflow_lanes", args),
        },
        kind="pending_reservation",
        why=why,
        next_check_s=read.cfg.dispatch.next_check_s,
        instruction="Inspect reservation owners before retrying",
    )


def _cold_failure_stream(read) -> dict[str, Any]:
    """Explain a missing pause/audit proof without inventing a pending reservation."""
    result = ACT.contract(read.cfg, [], controller=read.me, repo=read.repo)
    result["state"] = "blocked"
    reason = (
        f"{_cold_error(read.cfg)}; pause/done marker budget is "
        f"dispatch.derived_marker_max_bytes={read.cfg.dispatch.derived_marker_max_bytes}"
    )
    inspection = ACT.mechanical_action(
        read.cfg,
        "wait",
        controller=read.me,
        repo=read.repo,
        why=reason,
        evidence=[{"kind": "cold_dispatch_proof", "detail": reason}],
    )
    result["actions"] = [
        _configured_wait(
            read,
            inspection,
            kind="cold_dispatch_proof",
            why=reason,
            next_check_s=read.cfg.dispatch.next_check_s,
            instruction="Recheck without overwriting durable state",
        )
    ]
    result["actions_total"] = len(result["actions"])
    result["actions_omitted"] = 0
    result["fingerprint"] = ACT.fingerprint(
        result["actions"], result["peers"], "blocked", result["caps"]
    )
    result["tick_id"] = f"tick:{result['fingerprint']}"
    return result
