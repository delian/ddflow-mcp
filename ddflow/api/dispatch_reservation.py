"""Bounded tick-reservation markers and native process identity checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..adapters import digest as DG
from ..infra import fsio as FS
from ..infra import procowner as PO
from .dispatch_pause import _PENDING_MAX_BYTES


def _pending_document(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate a bounded no-follow marker version."""
    raw = FS.read_regular_file_nofollow(path, limit=_PENDING_MAX_BYTES + 1)
    if raw is None or len(raw) > _PENDING_MAX_BYTES:
        return None, None
    try:
        material = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None, None
    if not isinstance(material, dict):
        return None, None
    return material, DG.content_digest(raw)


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
