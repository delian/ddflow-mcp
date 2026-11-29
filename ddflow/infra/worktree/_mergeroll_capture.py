"""Private capture metadata and native process/descriptor setup primitives."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ddflow.adapters import proc as P

_CAPTURE_MARKER = "CAPTURE"
_CAPTURE_PAYLOAD = "payload"
_CAPTURE_FORMAT = b"ddflow merge put-back capture v1\n"
_CAPTURE_PENDING_FORMAT = b"ddflow merge put-back capture pending\n"
_CAPTURE_DIR_MODE = 0o700


def _chmod_capture_fd(fd: int) -> None:
    """Permission one open capture directory, never the path a peer may have substituted."""
    try:
        os.fchmod(fd, _CAPTURE_DIR_MODE)
    except OSError as original:
        # Linux O_PATH descriptors reject fchmod. Their stable proc/devfd name still names
        # the OPEN directory even when the capture pathname has become somebody else's link.
        for root in ("/proc/self/fd", "/dev/fd"):
            try:
                Path(root, str(fd)).chmod(_CAPTURE_DIR_MODE)
            except OSError:
                continue
            return
        raise original


def _mkdir_capture_isolated(path: Path) -> tuple[int, int]:
    """Create in a child's own umask and return the fresh directory's device and inode."""
    try:
        made = P.run(
            [
                sys.executable,
                "-c",
                "import os,sys; os.umask(0); os.mkdir(sys.argv[1], 0o700); "
                "st=os.stat(sys.argv[1], follow_symlinks=False); "
                "print(st.st_dev, st.st_ino)",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=P.TIMEOUTS["probe"],
        )
    except (OSError, P.TimeoutExpired) as exc:
        raise OSError(f"isolated capture directory creation failed ({exc})") from exc
    if made.returncode:
        raise OSError(f"isolated capture directory creation failed: {made.stderr.strip()}")
    try:
        fields = tuple(int(field) for field in made.stdout.split())
        reported_dev, reported_ino = fields
    except ValueError as exc:
        raise OSError("isolated capture directory creation reported invalid identity") from exc
    return reported_dev, reported_ino
