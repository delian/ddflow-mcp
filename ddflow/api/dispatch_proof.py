"""Terminated-record locations, bounded window reads and exact dispatch audit proofs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters import digest as DG
from ..adapters.fsio_beneath import _read_nofollow as read_range_nofollow
from ..core.events import Event
from ..infra import fsio as FS
from ..services.dispatch import actions as ACT

# One unreadable record becomes each caller's bounded unavailable result. JSONDecodeError
# is already a ValueError; deep decoding failures belong here rather than escaping readers.
_UNREADABLE_RECORD_ERRORS = (
    AttributeError,
    KeyError,
    TypeError,
    UnicodeDecodeError,
    ValueError,
    RecursionError,
)


def _audit_locations(log, locate) -> dict[str, dict[str, Any]]:
    """One cold authoritative pass which also retains exact byte locations."""
    locations = {}
    for path in log.shards():
        raw = FS.read_regular_file_nofollow(path)
        if raw is None:
            raise OSError("authoritative audit shard could not be read")
        offset = 0
        chunks = raw.split(b"\n")
        for index, chunk in enumerate(chunks):
            if index == len(chunks) - 1 and not raw.endswith(b"\n"):
                # Keep earlier completed records; an unterminated tail is not authoritative.
                break
            terminated = chunk + b"\n"
            record = terminated[:-1] if terminated.endswith(b"\n") else terminated
            if not record.strip():
                offset += len(terminated)
                continue
            try:
                event = Event.from_json(record.decode("utf-8"))
            except _UNREADABLE_RECORD_ERRORS as error:
                offset += len(terminated)
                raise ValueError("authoritative shard contains an unparseable record") from error
            if event.kind == "dispatch.acted" and event.id and event.id != event.compute_id():
                offset += len(terminated)
                raise ValueError("dispatch audit id does not match its content")
            fingerprint = event.data.get("fingerprint")
            if isinstance(fingerprint, str) and fingerprint in ACT.acted_fingerprints([event]):
                locations.setdefault(fingerprint, locate(path, event, offset, record))
            offset += len(terminated)
    return locations


def _read_audit_window(log, window: tuple[Path, int, int, int], reader=None) -> bytes | None:
    """Read one validated window, with the preceding newline when it has one."""
    path, offset, size, file_size = window
    if reader is None:
        reader = read_range_nofollow
    try:
        if offset:
            data, actual = reader(path, offset - 1, size + 1)
            if actual != file_size or not data.startswith(b"\n"):
                return None
            data = data[1:]
        else:
            data, actual = reader(path, 0, size)
        if actual != file_size or len(data) < size:
            return None
    except OSError:
        return None
    return data[:size]


def _audit_is_proven(log, fingerprint: str, locator: Any, audit_window, read_record) -> bool:
    """Verify the exact event line named by its byte offset and digest."""
    try:
        window = audit_window(log, locator)
        if window is None:
            return False
        record = read_record(log, window)
        if record is None or DG.content_digest(record) != locator.get("digest"):
            return False
        event = Event.from_json(record.decode("utf-8"))
    except _UNREADABLE_RECORD_ERRORS:
        return False
    return (
        event.kind == "dispatch.acted"
        and (not event.id or event.id == event.compute_id())
        and event.data.get("fingerprint") == fingerprint
        and isinstance(locator.get("id"), str)
        and (event.id or event.compute_id()) == locator["id"]
    )
