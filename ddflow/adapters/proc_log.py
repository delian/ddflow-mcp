"""Run a declared shell command with bounded output in its existing process group."""

from __future__ import annotations

import os
import shlex
import sys
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from typing import BinaryIO

from . import fsio, proc


def shell_line(command: str, limit: int, log_path: Path) -> str:
    """Wrap an already-authorized command without interpolating it into the outer shell."""
    return "exec " + shlex.join(
        (sys.executable, "-m", __name__, str(limit), str(log_path), command)
    )


def _drain(source: BinaryIO, target: BinaryIO, limit: int, log_path: Path) -> None:
    """Keep draining after the log fills so the server never blocks on its own output."""
    remaining = limit
    while chunk := source.read1(DEFAULT_BUFFER_SIZE):
        if remaining:
            try:
                with fsio.file_lock(log_path, 0, create=False, read_only=True):
                    capacity = max(0, limit - os.fstat(target.fileno()).st_size)
                    retained = chunk[:capacity]
                    target.write(retained)
                    target.flush()
                    remaining = capacity - len(retained)
            except fsio.LockTimeout:
                continue
            except OSError:
                remaining = 0


def _run(command: str, limit: int, log_path: Path) -> int:
    # The caller started this adapter in its own session. The command inherits that
    # process group, so the review still owns the server and its output drain together.
    return proc.run_shell_in_group(
        command, lambda output: _drain(output, sys.stdout.buffer, limit, log_path)
    )


if __name__ == "__main__":
    raise SystemExit(_run(sys.argv[3], int(sys.argv[1]), Path(sys.argv[2])))
