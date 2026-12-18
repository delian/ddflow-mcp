"""What the pty supervisor tests share: reading a lane's io log, and holding a child's output."""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.services import lane_iolog as IO

#: Put before a child's body: it prints only once the test touches ``go``, waiting at most 60 s.
WAIT_FOR_GO = """
for _ in range(1200):
    if os.path.exists({go!r}):
        break
    time.sleep(0.05)
else:
    sys.exit("never told to go")
"""


def frames(work: Path) -> list[dict]:
    """The frames written so far. A last line with no newline is still being written: the next
    read has it. A rotation may move the file away between two looks."""
    try:
        text = (work / IO.FILE).read_text()
    except FileNotFoundError:
        return []
    lines = text.split("\n")[:-1]
    return [json.loads(x) for x in lines if x.strip()]
