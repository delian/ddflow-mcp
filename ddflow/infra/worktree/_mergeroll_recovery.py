"""Bounded, ownership-checked recovery of interrupted merge put-back captures."""

from __future__ import annotations

import stat
from itertools import islice
from pathlib import Path

from ddflow.adapters.fs import (
    link_file_exclusive,
    scan_capture_entries,
)

from .. import fsio as RFS

#: Crash recovery is deliberately bounded; reaching either limit leaves named recovery state.
_RECOVERY_DIRS = 32
_RECOVERY_ENTRIES = 64
_CAPTURE_MARKER = "CAPTURE"
_CAPTURE_PAYLOAD = "payload"
_CAPTURE_FORMAT = b"ddflow merge put-back capture v1\n"
_CAPTURE_PENDING_FORMAT = b"ddflow merge put-back capture pending\n"
_CAPTURE_DIR_MODE = 0o700


def _return_capture(tree: Path, path: str, capture: tuple[Path, Path] | None, reason: str) -> str:
    """Return a changed entry without replacing any new path, or keep an explicit recovery."""
    if capture is None:
        return reason
    scratch, captured = capture
    on_disk = tree / path
    if on_disk.exists() or on_disk.is_symlink():
        return f"{reason}; {on_disk} appeared too, so both it and recovery {captured} were kept"
    if not captured.is_symlink() and not captured.is_file():
        return f"{reason}; the captured entry remains at {captured} for a person to restore"
    try:
        # Preserve the exact entry: hard-link relationships, timestamps and inode metadata all
        # stay intact. Unsupported links keep an actionable capture instead of substituting a copy.
        link_file_exclusive(captured, on_disk)
    except OSError as exc:
        return (
            f"{reason}; could not return it without replacing another path ({exc}); kept {captured}"
        )
    RFS.rmtree_owned(scratch)
    return reason


def _recover_one_capture(tree: Path, scratch: Path) -> str:
    """Recover one marked directory, or return the explicit reason it must be retained."""
    payload = scratch / _CAPTURE_PAYLOAD
    marker = scratch / _CAPTURE_MARKER
    try:
        marker_stat = marker.lstat()
        formats = (_CAPTURE_FORMAT, _CAPTURE_PENDING_FORMAT)
        marker_bytes = b""
        if stat.S_ISREG(marker_stat.st_mode) and marker_stat.st_size in {
            len(fmt) for fmt in formats
        }:
            marker_bytes = marker.read_bytes()
        if marker_bytes == _CAPTURE_PENDING_FORMAT:
            return f"{scratch}: incomplete capture setup or move; left for a person"
        if marker_bytes != _CAPTURE_FORMAT:
            return ""
    except FileNotFoundError:
        return ""  # no marker means this prefix is not owned put-back recovery state
    except OSError as exc:
        return f"{scratch}: could not inspect capture ownership ({exc}); left for a person"
    try:
        payload_mode = payload.lstat().st_mode
    except FileNotFoundError:
        return f"{scratch}: marked capture payload is missing; left for a person"
    except OSError as exc:
        return f"{scratch}: could not inspect marked capture payload ({exc}); left for a person"
    if not stat.S_ISDIR(payload_mode):
        return f"{scratch}: marked capture payload is not a directory; left for a person"
    try:
        entries, seen = scan_capture_entries(payload, _RECOVERY_ENTRIES)
    except OSError as exc:
        return f"{scratch}: could not enumerate capture ({exc}); left for a person"
    if seen > _RECOVERY_ENTRIES:
        return f"{scratch}: recovery entry limit reached; left for a person"
    if not entries:
        try:
            RFS.rmtree_owned(scratch, ignore_errors=False)
        except OSError as exc:
            return f"{scratch}: could not remove empty capture ({exc}); left for a person"
        if scratch.exists():
            return f"{scratch}: empty capture directory remains; left for a person"
        return ""
    if len(entries) != 1:
        return f"{scratch}: ambiguous interrupted put-back; left for a person"
    captured = entries[0]
    path = captured.relative_to(payload).as_posix()
    reason = f"{path}: interrupted put-back recovery from {captured}"
    problem = _return_capture(tree, path, (scratch, captured), reason)
    return problem if scratch.exists() else ""


def _recover_captures(tree: Path) -> list[str]:
    """Return marked captures stranded by process/host termination, within explicit bounds.

    The path below the marked ``payload/`` is the original repository-relative name, including
    any root or nested .gitignore. Callers hold the repository put-back lock, so a live capture
    cannot look abandoned. Unknown directories and existing replacement paths remain untouched.
    """
    problems = []
    directories = list(
        islice(
            (p for p in tree.glob(".ddflow-put-back-*") if p.is_dir() and not p.is_symlink()),
            _RECOVERY_DIRS + 1,
        )
    )
    if len(directories) > _RECOVERY_DIRS:
        problems.append(
            f"more than {_RECOVERY_DIRS} interrupted put-back directories; "
            "recovery stopped at its bound"
        )
    problems.extend(
        problem
        for scratch in directories[:_RECOVERY_DIRS]
        if (problem := _recover_one_capture(tree, scratch))
    )
    return problems
