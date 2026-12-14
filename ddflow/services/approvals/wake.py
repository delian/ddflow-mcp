"""Tell the lane that asked what became of its approval or question (RA-answered-wake).

The event log is the truth: what is owed is DERIVED from the folded asks and the clock, so an
answer given by any channel, a withdrawal, a sibling that superseded the request and a clock
running out are all the same thing here, also when no command of the asker's was running. The
message itself is a lane inbox message (reason ``approval``), which the asker reads at its next
`wait`, `watch`, `heartbeat` or `brief`. It names the request and what to do next, never an
answer's text. One marker file per ask and outcome, under the gitignored ``.ddflow/local``, keeps
it to one message; a refused send drops the marker again, so it is retried.

Ports and adapters: no new port. Time is read through `adapters.clock`; the files are this
service's own local store beside the inbox, under the project's `.ddflow/local`. This module
derives and sends (services); `api/ask_wake` adds the resume (api)."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import clock
from ...core.handlers.asks import (
    ANSWERED,
    APPROVED,
    EXPIRED,
    PENDING,
    QUESTION,
    SUPERSEDED,
    WITHDRAWN,
    asks_of,
    status,
)
from ...core.slug import safe_filename
from ...infra.tomlcfg import atomic_write
from .. import inbox as IB
from .question import record_of

REASON = "approval"
MARKERS = Path(".ddflow") / "local" / "asknotify"
REVOKED = "revoked"
#: A marker still empty after this many seconds is a send that died half way, not one under way.
_STALE_CLAIM_S = 60.0


@dataclass(frozen=True)
class Notice:
    """What one asker has to hear about one of its asks."""

    ask: str
    agent: str
    outcome: str
    item: str
    text: str


def _outcome(row: dict[str, Any], now: float) -> str:
    state = status(row, now)
    if state == ANSWERED:
        return row["outcome"] if row["type"] != QUESTION else ANSWERED
    if state == WITHDRAWN and row.get("revoked_by"):
        return REVOKED
    return state if state in (WITHDRAWN, EXPIRED, SUPERSEDED) else ""


def _settled_at(rows: dict[str, dict[str, Any]], row: dict[str, Any], outcome: str) -> float:
    if outcome == REVOKED:
        stamp = row.get("revoked_at", "")
    elif outcome == SUPERSEDED:
        stamp = rows.get(row.get("superseded_by", ""), {}).get("answered_at", "")
    else:
        stamp = row["answered_at"] or row["expires_at"]
    return clock.epoch(stamp, default=0.0)


def _needless(st, row: dict[str, Any], outcome: str, item: str) -> bool:
    """Whether the asker has nothing to learn from this ask."""
    if row["policy"]:  # a standing rule answered the asker's own call, in that call
        return True
    if outcome == WITHDRAWN and row["answered_by"] == row["requested_by"]:
        return True
    if row["state"] == ANSWERED and row["uses"] and row["used"] >= row["uses"]:
        return True  # spent, or handed over: it knows
    if outcome == EXPIRED:
        unit = st.items.get(item)
        return unit is not None and unit.terminal
    return False


def _text(row: dict[str, Any], outcome: str) -> str:
    ask = row["id"]
    if row["type"] == QUESTION:
        if outcome == ANSWERED:
            return (
                f"Your question {ask} was answered: `ddflow wait --approval {ask}` hands it to you."
            )
        return f"Your question {ask} was {outcome} without an answer: ask again if still needed."
    head = f"Approval {ask} ({row['verb'] or 'request'}) is {outcome}"
    if outcome == APPROVED:
        return f"{head}: re-run the gated command with --approval {ask}."
    if outcome == SUPERSEDED:
        winner = row.get("superseded_by", "")
        return (
            f"{head} by {winner}, which covers the same command and was approved: re-run it with "
            f"--approval {winner}."
        )
    if outcome == EXPIRED:
        return f"{head}: nobody answered in time. Run the gated command again to file a new one."
    if outcome == WITHDRAWN:
        return f"{head}: file the request again if the command is still needed."
    return f"{head}: do not re-run the gated command with it; take another route."


def owed(st, cfg, *, agent: str = "", now: float | None = None) -> list[Notice]:
    """The settled asks (of ``agent``, else of everyone) their asker should hear of, oldest first.
    Only those settled within ``[wake].approval_window_s``: history is not news."""
    if not cfg.wake.approval:
        return []
    now = CLOCK.wall() if now is None else now
    rows = asks_of(st)
    out: list[tuple[float, Notice]] = []
    for row in rows.values():
        asker = row["requested_by"]
        if not asker or (agent and asker != agent):
            continue
        outcome = _outcome(row, now)
        if not outcome:
            continue
        # a denial is narrowed by its own word; so is every other outcome
        if outcome not in cfg.wake.approval_reasons:
            continue
        at = _settled_at(rows, row, outcome)
        if now - at > cfg.wake.approval_window_s:
            continue
        item = str(record_of(row).get("item") or "") or (
            row["subject"] if row["subject"] in st.items else ""
        )
        if not _needless(st, row, outcome, item):
            out.append((at, Notice(row["id"], asker, outcome, item, _text(row, outcome))))
    return [n for _at, n in sorted(out, key=lambda x: x[0])]


def _claim_marker(repo: Path, note: Notice) -> Path | None:
    """This caller's claim to send the message: an empty marker, made exclusively. None when it
    was sent (the marker says so) or another caller is sending it now."""
    path = Path(repo) / MARKERS / safe_filename(f"{note.ask}-{note.outcome}", repl="_", max=120)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            found = path.stat()
            if not found.st_size and CLOCK.wall() - found.st_mtime > _STALE_CLAIM_S:
                path.unlink()
        path.open("x").close()
    except OSError:  # it exists, or nothing can be written: an inbox would not take it either
        return None
    return path


def notify(repo: Path, cfg, st, *, agent: str = "", now: float | None = None) -> list[Notice]:
    """Put every owed message in its asker's inbox, once; the ones sent by THIS call."""
    sent = []
    for note in owed(st, cfg, agent=agent, now=now):
        marker = _claim_marker(repo, note)
        if marker is None:
            continue
        msg, _why = IB.send(
            repo,
            note.agent,
            note.text,
            reason=REASON,
            sender="ddflow",
            item=note.item,
            max_chars=cfg.lease.inbox_max_chars,
            max_pending=cfg.lease.inbox_max_pending,
            ttl_s=cfg.lease.inbox_ttl_s,
        )
        with contextlib.suppress(OSError):
            if msg is None:
                marker.unlink()
            else:
                atomic_write(marker, "sent")
        if msg is not None:
            sent.append(note)
    return sent


def _next_due(st, agent: str) -> float:
    """When ``agent``'s earliest still-pending ask runs out (inf: it has none)."""
    now = CLOCK.wall()
    return min(
        (
            clock.epoch(r["expires_at"], default=0.0)
            for r in asks_of(st).values()
            if r["requested_by"] == agent and status(r, now) == PENDING
        ),
        default=float("inf"),
    )


class ExpiryWatch:
    """For a waiting loop: an ask that runs out appends no event, so the loop asks here. The
    state is read again only when the asker's next pending ask is due."""

    def __init__(self, repo: Path, st, agent: str, load) -> None:
        self._repo, self._agent, self._load = repo, agent, load
        self._due = _next_due(st, agent)

    def tick(self) -> None:
        if CLOCK.wall() < self._due:
            return
        cfg, st = self._load()
        notify(self._repo, cfg, st, agent=self._agent)
        self._due = _next_due(st, self._agent)
