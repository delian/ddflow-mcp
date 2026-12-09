"""`ddflow review status <item>`: what a running (or just ended) detached review has said.

A review takes 15 to 60 minutes. Each chunk's state is printed as it happens and lands in the
detached job log (`.ddflow/local/jobs/<item>-<stamp>.log`); this reads that log back, so a
caller can tell a slow reviewer from a hung one without tailing a file, and shed a stalled one
early (B-review-gate-output-buffered). Read-only; the log is the one source."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services import jobs as J
from ..services.gates import running as RUN
from .jobs import JOB_LOG_DIR
from .review.gate import _REVIEW_LOCK_GATE

#: A chunk line `_Progress` prints: `  [reviewer] chunk n/m (files): STATE ...`.
_CHUNK = re.compile(
    r"^\s*\[(?P<who>[^\]]*)\] chunk (?P<n>\d+)/(?P<m>\d+) \([^)]*\): (?P<state>[^,:]+)"
)
#: A tick line: `  [reviewer] ... waiting on k of m chunk(s)[ on retry] (1, 3), ...`.
_WAIT = re.compile(
    r"^\s*\[(?P<who>[^\]]*)\] \.\.\. waiting on \d+ of (?P<m>\d+) chunk\(s\)[^(]*\((?P<ns>[\d, ]+)\)"
)
#: How many trailing lines of the log `text` carries.
TAIL_LINES = 12


def _latest_log(repo: Path, item: str) -> Path | None:
    stamp = re.compile(rf"^{re.escape(item)}-\d{{8}}T")
    logs = [p for p in (repo / JOB_LOG_DIR).glob(f"{item}-*.log") if stamp.match(p.name)]
    return max(logs, key=lambda p: p.name, default=None)


def _chunks(lines: list[str]) -> list[dict[str, Any]]:
    """The last state each (reviewer, chunk) reached, in the order first reported."""
    seen: dict[tuple[str, int], dict[str, Any]] = {}
    for ln in lines:
        w = _WAIT.match(ln)
        if w:  # the tick names what is awaited NOW: those chunks are waiting again
            for n in (int(x) for x in w["ns"].split(",")):
                seen[(w["who"], n)] = {
                    "reviewer": w["who"],
                    "chunk": n,
                    "of": int(w["m"]),
                    "state": "waiting",
                }
            continue
        m = _CHUNK.match(ln)
        if m:
            row = {
                "reviewer": m["who"],
                "chunk": int(m["n"]),
                "of": int(m["m"]),
                "state": m["state"].strip(),
            }
            seen[(m["who"], int(m["n"]))] = row
    return list(seen.values())


def status(repo: Path, item: str, *, tail: int = TAIL_LINES) -> O.Outcome:
    """The progress of ``item``'s latest detached review; exit 2 when no log exists."""
    log = _latest_log(repo, item)
    if log is None:
        return O.nothing(
            "review.status",
            f"no review log for {item!r} under {JOB_LOG_DIR}: a review run in the foreground "
            "streams to its own terminal; `ddflow review ITEM --detach` writes a log this reads",
            id=item,
        )
    text = log.read_text(encoding="utf-8", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith(J.EXIT_MARK)]
    done = J._EXIT_RE.search(text)
    live = RUN.live_run_any(repo, item, _REVIEW_LOCK_GATE) is not None
    state = f"exited {done.group(1)}" if done else ("running" if live else "unknown (no exit mark)")
    tail = "\n".join(lines[-max(1, tail) :])
    return O.ok(
        "review.status",
        id=item,
        log=str(log),
        state=state,
        chunks=_chunks(lines),
        text=f"review of {item}: {state}; log {log}\n{tail}",
    )
