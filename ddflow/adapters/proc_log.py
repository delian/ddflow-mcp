"""Run a declared shell command with bounded output in its existing process group."""

from __future__ import annotations

import shlex
import sys
from typing import BinaryIO

from . import fsio, proc

LOG_LIMIT = 1024 * 1024
_READ_SIZE = 64 * 1024


def shell_line(command: str) -> str:
    """Wrap an already-authorized command without interpolating it into the outer shell."""
    return "exec " + shlex.join((sys.executable, "-m", __name__, command))


def _drain(source: BinaryIO, target: BinaryIO, limit: int) -> None:
    """Keep draining after the log fills so the server never blocks on its own output."""
    remaining = limit
    while chunk := source.read1(_READ_SIZE):
        if remaining:
            try:
                remaining = fsio.append_capped(target, chunk, limit)
            except BlockingIOError:
                continue
            except OSError:
                remaining = 0


def _run(command: str) -> int:
    # The caller started this adapter in its own session. The command inherits that
    # process group, so the review still owns the server and its output drain together.
    return proc.run_shell_in_group(
        command, lambda output: _drain(output, sys.stdout.buffer, LOG_LIMIT)
    )


if __name__ == "__main__":
    raise SystemExit(_run(sys.argv[1]))
