"""Serialize merge transactions that mutate the same target checkout.

The lock belongs to the checkout's git directory, beside its index rather than to a
coordinator object or process. Independent coordinators therefore share it, while two
checkouts of one repository retain independent merge capacity. The kernel releases the
flock when its owner dies; the empty lock file is deliberately never removed or replaced.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar

from ...adapters import fsio

Result = TypeVar("Result")
LOCK_NAME = "ddflow-target-merge.lock"


def _git_dir(checkout: Path) -> Path:
    """Read only the target's own .git metadata, never an inherited GIT_DIR redirect."""
    checkout = checkout.resolve()
    git_dir = checkout / ".git"
    if git_dir.is_file():
        lines = git_dir.read_text().splitlines()
        header = lines[0] if lines else ""
        if not header.startswith("gitdir: "):
            raise RuntimeError(f"could not locate the merge target git directory for {checkout}")
        git_dir = Path(header.removeprefix("gitdir: ").strip())
        if not git_dir.is_absolute():
            git_dir = checkout / git_dir
    if not git_dir.is_dir():
        raise RuntimeError(f"could not locate the merge target git directory for {checkout}")
    return git_dir.resolve()


@contextlib.contextmanager
def checkout_lock(checkout: Path, timeout_s: float) -> Iterator[Path]:
    """Hold the merge lock for ``checkout`` and yield its stable, persistent path."""
    lock = _git_dir(checkout) / LOCK_NAME
    with fsio.file_lock(lock, timeout_s):
        yield lock


def run_exclusive(checkout: Path, operation: Callable[[], Result], *, timeout_s: float) -> Result:
    """Run one complete merge transaction while excluding peers on the same checkout."""
    with checkout_lock(checkout, timeout_s):
        return operation()
