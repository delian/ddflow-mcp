"""Small helpers of the shim: its log, bounded line reading, typed errors, finding the project.

Stdlib only. Nothing here ever writes a message body anywhere.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

WORKER_LOST, WORKER_UNAVAILABLE, INCOMPATIBLE = -32001, -32002, -32003


def log(text: str) -> None:
    """Static words and numbers only (never a message): stderr is the client's log."""
    try:
        sys.stderr.write(f"ddflow-mcp-shim: {text}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def find_repo(start: Path, env: Mapping[str, str]) -> Path:
    """The PRIMARY checkout of `start` (or `DDFLOW_REPO`), else `start` itself."""
    where = Path(env.get("DDFLOW_REPO") or start)
    try:
        r = subprocess.run(
            ["git", "-C", str(where), "rev-parse", "--git-common-dir"],
            capture_output=True,  # bytes: a path is the filesystem's, decoded as the filesystem does
            stdin=subprocess.DEVNULL,  # never the client's stream
            timeout=10,
        )
        text = os.fsdecode(r.stdout).strip()
        if r.returncode == 0 and text:
            common = Path(text)
            found = (common if common.is_absolute() else where / common).resolve().parent
            if found.is_dir():
                return found
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return where.resolve()


#: `read_line`'s oversize kinds: the whole line was read / its rest is still unread.
OVERSIZE_DONE, OVERSIZE_PENDING = 1, 2


def read_line(stream: Any, limit: int) -> tuple[str | None, int]:
    """`(line, 0)`, `(None, 0)` at EOF, or `("", n)` for a line over `limit` BYTES: `n` is 1 when
    the whole line was read, 2 when its rest is still unread (`discard_line` skips it, after the
    caller has said so). A text stream's `readline(size)` counts characters (up to 4 bytes each),
    so the size is measured on the encoded line."""
    line = stream.readline(limit + 1)
    if not line:
        return None, 0
    complete = line.endswith("\n")
    size = len(line) if isinstance(line, bytes) else len(line.encode("utf-8", "replace"))
    if size - complete > limit or (len(line) > limit and not complete):
        return "", OVERSIZE_DONE if complete else OVERSIZE_PENDING
    return line, 0


def discard_line(stream: Any) -> None:
    """Skip to the end of the current line, in chunks (memory stays bounded)."""
    while True:
        rest = stream.readline(65536)
        if not rest or rest.endswith("\n"):
            return


def fail(rid: Any, code: int, message: str, ddflow: str, **extra: Any) -> dict[str, Any]:
    data = {"ddflow": {"code": ddflow, **extra}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message, "data": data}}


def lost(rid: Any) -> dict[str, Any]:
    return fail(
        rid,
        WORKER_LOST,
        "ddflow's worker stopped while serving this call, so it was not completed: retry the call",
        "worker_lost",
        retry=True,
    )
