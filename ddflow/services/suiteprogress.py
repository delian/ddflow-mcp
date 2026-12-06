"""Per-invocation evidence for foreground CI progress."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..infra import fsio
from .suitequeue import read_note


def queued_run(queue: Path, run_id: str, stale_s: float) -> bool:
    """Whether a live ticket carries this run's identity."""
    now = CLOCK.wall()
    for path in queue.glob("*.ticket"):
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime <= stale_s and read_note(path).get("run_id") == run_id:
                return True
    return False


def _activity_lock(directory: Path, run_id: str) -> Path:
    return directory / "test-activity" / f"{content_digest(run_id, errors='surrogatepass')}.lock"


def _remove_marker(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def test_activity(directory: Path, run_id: str) -> Iterator[None]:
    """Mark the test stage while it runs, without taking a suite slot."""
    with contextlib.ExitStack() as marker:
        if run_id:
            path = _activity_lock(directory, run_id)
            # Reporting is best-effort and must never stop a test stage.
            with contextlib.suppress(OSError):
                marker.enter_context(fsio.file_lock(path, 0))
                marker.callback(_remove_marker, path)
        yield


def tests_active(directory: Path, run_id: str) -> bool:
    """Check the stage lock without creating it. A dead runner's lock is free."""
    try:
        with fsio.file_lock(_activity_lock(directory, run_id), 0, read_only=True):
            return False
    except fsio.LockTimeout:
        return True
    except OSError:
        return False
