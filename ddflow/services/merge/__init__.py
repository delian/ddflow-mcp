"""Serialize merge transactions that mutate the same target checkout.

The lock belongs to the checkout's git directory, beside its index rather than to a
coordinator object or process. Independent coordinators therefore share it, while two
checkouts of one repository retain independent merge capacity. The kernel releases the
flock when its owner dies; the empty lock file is deliberately never removed or replaced.

Ports and adapters: the caller injects git-directory location through its existing git
port (the pilot uses its allow-listed, environment-scrubbed ``Sandbox.git``); process
exclusion reuses ``adapters.fsio.file_lock``. This service is the coordination policy,
performs no IO itself, and needs no new port or fake.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar

from ...adapters import fsio

Result = TypeVar("Result")
LOCK_NAME = "ddflow-target-merge.lock"
__all__ = ["LOCK_NAME", "checkout_lock", "run_exclusive"]


@contextlib.contextmanager
def checkout_lock(
    checkout: Path, timeout_s: float, locate: Callable[[Path], Path]
) -> Iterator[Path]:
    """Hold the injected target's merge lock and yield its stable, persistent path."""
    lock = locate(checkout) / LOCK_NAME
    with fsio.file_lock(lock, timeout_s):
        yield lock


def run_exclusive(
    checkout: Path,
    operation: Callable[[], Result],
    *,
    timeout_s: float,
    locate: Callable[[Path], Path],
) -> Result:
    """Run one complete merge transaction while excluding peers on the same checkout."""
    with checkout_lock(checkout, timeout_s, locate):
        return operation()
