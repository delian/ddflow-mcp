"""Bounded tick-reservation markers and native process identity checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..infra import procowner as PO
from .dispatch_pause import _pending_document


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
