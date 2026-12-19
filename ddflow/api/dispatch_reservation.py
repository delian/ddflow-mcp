"""Bounded tick-reservation markers and native process identity checks."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from ..adapters.proc import current_pid
from ..infra import fsio as FS
from ..infra import procowner as PO
from ..services.dispatch import actions as ACT
from .dispatch_pause import (
    _cold_error,
    _index_dir,
    _marker_limit,
    _pause_with_transition,
    _pending_document,
    _shard_mark,
)
from .dispatch_pause import (
    _verified_pause_checkpoint as _verified_preflight_pause_checkpoint,
)

_FINGERPRINT_LENGTH = 24
_FINGERPRINT_CHARS = frozenset("0123456789abcdef")


def _tick_paths(repo: Path, fingerprint: str) -> tuple[Path, Path]:
    if len(fingerprint) != _FINGERPRINT_LENGTH or not set(fingerprint) <= _FINGERPRINT_CHARS:
        raise ValueError(f"invalid dispatch fingerprint in index: {fingerprint[:40]!r}")
    parent = _index_dir(repo) / fingerprint[:2]
    return parent / f"{fingerprint}.pending", parent / f"{fingerprint}.json"


def _resident(log) -> PO.Instance:
    pid = current_pid()
    return PO.Instance(
        session=log.agent_id,
        boot_id=PO.boot_id(),
        pidns=PO.pid_namespace(),
        host=PO.hostname(),
        pid=pid,
        start=PO.proc_start(pid),
    )


def _observable_reservation(reservation: Any) -> bool:
    return (
        isinstance(reservation, dict)
        and type(reservation.get("pid")) is int
        and all(
            isinstance(reservation.get(key), str) and reservation.get(key)
            for key in ("session", "boot_id", "pidns", "start", "host")
        )
    )


def _pending_process(log, pending: Path, resident: PO.Instance) -> tuple[str, str | None]:
    """Classify a reservation without treating unknown or foreign identity as dead."""
    material, marker_fingerprint = _pending_document(pending)
    if material is None or not material.get("reservation_id"):
        return "unknown", None
    reservation = material.get("reservation")
    if not _observable_reservation(reservation) or not _observable_reservation(vars(resident)):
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


def _done_tick(log, done: Path, fingerprint: str, audit_is_proven) -> str | None:
    """Confirm the done marker names the requested stream and has a durable audit."""
    material = _pending_document(done, limit=_marker_limit(log.root))[0]
    if isinstance(material, dict) and material.get("fingerprint") not in (None, fingerprint):
        return None
    audit = material.get("audit") if isinstance(material, dict) else None
    if not audit_is_proven(log, fingerprint, audit):
        # The outer recovery loop can repair this snapshot outside the append lock.
        return None
    return "done"


def _reservation_for_completion(
    done_material: dict[str, Any], stream: dict[str, Any], pending: Path | None
) -> tuple[str | None, bool]:
    """Preserve a durable reservation binding, or repair a matching legacy marker."""
    fields = ("fingerprint", "tick_id")
    if any(key in done_material and done_material[key] != stream.get(key) for key in fields):
        return None, False
    binding = done_material.get("reservation_digest", stream.get("_reservation_digest"))
    if binding is not None and not isinstance(binding, str):
        return None, False
    if pending is None or not pending.exists():
        return binding, True
    material, actual = _pending_document(pending)
    # A present null records completion with no reservation. Only missing legacy
    # fields can be migrated from a pending marker for this exact stream.
    if "reservation_digest" not in done_material and "_reservation_digest" not in stream:
        if isinstance(material, dict) and all(
            material.get(key) == stream.get(key) for key in fields
        ):
            binding = actual
    return binding, isinstance(binding, str) and binding == actual


def _verified_pause_checkpoint(log, rebuild, checkpoint=None):
    """Recheck only the bounded publication against its verified preflight checkpoint."""
    if checkpoint is None:
        return _verified_preflight_pause_checkpoint(log, rebuild)
    if type(checkpoint.get("paused")) is not bool:
        return None
    try:
        mark = _shard_mark(log)
        marker = _pending_document(
            _index_dir(log.root) / "paused.json", limit=_marker_limit(log.root)
        )[0]
    except (OSError, ValueError, TypeError):
        return None
    if mark != checkpoint.get("current_mark"):
        return None
    if not isinstance(marker, dict) or marker.get("controller") != log.agent_id:
        return None
    if any(
        marker.get(key) != checkpoint.get(key) for key in ("paused", "mark", "proof", "transition")
    ):
        return None
    return {**checkpoint, "current_mark": mark}


def _complete_marker_locked(log, stream, done, pending, checkpoint, tools) -> bool:
    """Complete a reservation-proof marker using the caller's established proof ports."""
    material = _pending_document(done, limit=_marker_limit(log.root))[0]
    if not isinstance(material, dict):
        material = {}
    audit = material.get("audit")
    if audit is None:
        audit = stream.get("_audit_locator") or tools["locate_recent"](log, stream["fingerprint"])
    if not tools["audit_is_proven"](log, stream["fingerprint"], audit):
        # Cold repair belongs to preparation, before this transaction.
        return False
    mark = _shard_mark(log)
    reservation_fingerprint, matches = _reservation_for_completion(material, stream, pending)
    if not matches:
        return False
    # Publish the binding before retiring the exact pending version.
    material.update(
        {
            "fingerprint": stream["fingerprint"],
            "tick_id": stream["tick_id"],
            "audit": audit,
            "mark": mark,
            "reservation_digest": reservation_fingerprint,
        }
    )
    if checkpoint is None:
        checkpoint = {}
    paused = checkpoint.get("paused")
    if type(paused) is not bool:
        return False
    FS.atomic_write(done, tools["encode_marker"](log, material))
    FS.fsync_dir(done.parent)
    if checkpoint.get("current_mark") != mark:
        paused = _pause_with_transition(log, checkpoint, tools["newer_pause"])
    if paused is None:
        return False
    checkpoint = {**checkpoint, "paused": paused, "current_mark": mark}
    written = tools["write_pause"](log.root, log, paused, log.agent_id, checkpoint=checkpoint)
    if written is False:
        return False
    proof = tools["verified_pause"](log, lambda: None, checkpoint=checkpoint)
    if not isinstance(proof, dict) or proof.get("paused") is not paused:
        return False
    if pending is not None:
        tools["delete_if_same"](pending, reservation_fingerprint)
    return True


def _delete_done_if_same(log, pending: Path, fingerprint, delete_if_same, marker_limit) -> bool:
    """Delete an exactly matching done file, retaining legacy two-argument hook ports."""
    check = inspect.signature(delete_if_same).parameters
    if "limit" in check or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in check.values()):
        return delete_if_same(pending, fingerprint, limit=marker_limit(log.root))
    return delete_if_same(pending, fingerprint)


def _configured_wait(cfg, controller, action, *, kind: str, why: str, instruction: str):
    """Apply wait mode and automatic-action budgets without hiding the blocking reason."""
    mode = cfg.act.get("wait") or "auto"
    zero_budget = cfg.actions_max == 0
    if zero_budget and mode != "off":
        mode = "ask"
    state = "waiting_operator" if mode == "ask" else "wait"
    if zero_budget:
        state = "operator_unavailable"
    owner = "operator" if mode != "auto" or zero_budget else controller or "control-session"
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
        bounded["question"] = (
            f"{why}. {instruction}: {ACT._command_text(action['next_call']['cli'])}"
        )
        bounded["retry_after_s"] = cfg.next_check_s
    if zero_budget:
        bounded["why"] = f"{bounded['why']}; no automatic action budget remains"
        bounded["blocker"]["detail"] = bounded["why"]
    bounded.pop("agent_action", None)
    return bounded


def _pending_wait_action(
    read, stream: dict[str, Any], tools: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    tools = {
        "tick_paths": _tick_paths,
        "pending_document": _pending_document,
        **(tools or {}),
    }
    fingerprint = stream["fingerprint"]
    pending, _done = tools["tick_paths"](read.repo, fingerprint)
    marker = tools["pending_document"](pending)[0]
    if (
        not isinstance(marker, dict)
        or marker.get("fingerprint") != fingerprint
        or marker.get("tick_id") != stream["tick_id"]
        or not isinstance(marker.get("reservation_id"), str)
        or not marker["reservation_id"]
        or not isinstance(marker.get("reservation"), dict)
        or not marker["reservation"]
    ):
        return None
    owner = marker["reservation"]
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
            "reservation_id": marker["reservation_id"],
            "path": str(pending),
            "reserver": who,
        }
    ]
    args = {"view": "owners"}
    cli = ACT._target("ddflow lanes owners", args, read.me, read.repo)
    return _configured_wait(
        read.cfg.dispatch,
        read.me,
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
        instruction="Inspect reservation owners before retrying",
    )


def _apply_blocked_cursor(stream: dict[str, Any], since: str) -> None:
    """Suppress a wait only after the current blocker has been reassessed."""
    if since == stream["fingerprint"]:
        stream.update(unchanged=True, actions=[])
        stream["actions_omitted"] = stream.get("actions_total", 0)


def _pending_absent(path: Path) -> bool:
    """Distinguish a missing reservation from one that exists but cannot be read."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _pending_blocked_view(data: dict[str, Any], action: dict[str, Any], since: str) -> None:
    total = int(data["actions_total"])
    data.update(
        state="blocked",
        actions=[action],
        actions_total=total + 1,
        actions_omitted=total,
        starts=[],
        moves=[],
        chains={"chains": []},
    )
    fingerprint = ACT.fingerprint(data["actions"], data["peers"], "blocked", data["caps"])
    data.update(fingerprint=fingerprint, tick_id=f"tick:{fingerprint}")
    _apply_blocked_cursor(data, since)


def _proof_wait_stream(
    cfg,
    controller: str,
    repo: Path,
    *,
    reason: str = "",
    kind: str = "cold_dispatch_proof",
    since: str = "",
) -> dict[str, Any]:
    """Expose a proof or checkpoint blocker with a bounded read-only next call."""
    result = ACT.contract(cfg, [], controller=controller, repo=repo)
    result["state"] = "blocked"
    reason = reason or (
        f"{_cold_error(cfg)}; pause/done marker budget is "
        f"dispatch.derived_marker_max_bytes={cfg.dispatch.derived_marker_max_bytes}"
    )
    inspection = ACT.mechanical_action(
        cfg,
        "wait",
        controller=controller,
        repo=repo,
        why=reason,
        evidence=[{"kind": kind, "detail": reason}],
    )
    result["actions"] = [
        _configured_wait(
            cfg.dispatch,
            controller,
            inspection,
            kind=kind,
            why=reason,
            instruction="Recheck without overwriting durable state",
        )
    ]
    result["actions_total"] = len(result["actions"])
    result["actions_omitted"] = 0
    result["fingerprint"] = ACT.fingerprint(
        result["actions"], result["peers"], "blocked", result["caps"]
    )
    result["tick_id"] = f"tick:{result['fingerprint']}"
    _apply_blocked_cursor(result, since)
    return result
