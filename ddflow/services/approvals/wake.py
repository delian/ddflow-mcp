"""Tell the lane that asked what became of its approval or question (RA-answered-wake).

The event log is the truth: what is owed is DERIVED from the folded asks and the clock, so an
answer given by any channel, a withdrawal, a sibling that superseded the request and a clock
running out are all the same thing here, also when no command of the asker's was running. The
message itself is a lane inbox message (reason ``approval``), which the asker reads at its next
`wait`, `watch`, `heartbeat` or `brief`. It names the request and what to do next, never an
answer's text. One marker file per ask and outcome, under the gitignored ``.ddflow/local``,
written after the send and under one lock, keeps it to one message: a refused or interrupted send
leaves no marker, so it is sent again, and a send whose marker was not written is found in the
inbox (pending or delivered) and not repeated.

Ports and adapters: no new port. Time is read through `adapters.clock`; the files are this
service's own local store beside the inbox, under the project's `.ddflow/local`. This module
derives and sends (services); `api/ask_wake` adds the resume (api)."""

from __future__ import annotations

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
    same_command_request,
    status,
)
from ...core.slug import safe_filename
from ...infra.fsio import file_lock
from ...infra.tomlcfg import atomic_write
from .. import inbox as IB
from .question import record_of, unproven

REASON = "approval"
MARKERS = Path(".ddflow") / "local" / "asknotify"
REVOKED = "revoked"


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


def _usable(row: dict[str, Any] | None, now: float) -> bool:
    """Whether the approval ``row`` would still admit a command of an agent it was not answered
    for: what `consume` refuses, and a standing rule's answer to another call, do not."""
    if row is None or row["state"] != ANSWERED or row["outcome"] != APPROVED or row["policy"]:
        return False
    answered = clock.epoch(row["answered_at"], default=0.0)
    if row["use_ttl_s"] > 0 and now > answered + row["use_ttl_s"]:
        return False
    return row["used"] < row["uses"]


def _text(row: dict[str, Any], outcome: str, winner: dict[str, Any] | None = None) -> str:
    """The message of one outcome; ``winner`` is the ask that superseded ``row``, when it can
    still be used."""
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
        by = f"{head} by {row.get('superseded_by', '')}, which covers the same command"
        if winner is None:
            return f"{by} and is not yours to use: run the gated command again if still needed."
        return f"{by} and was approved: re-run it with --approval {winner['id']}."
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
            winner = rows.get(row.get("superseded_by", ""))
            out.append(
                (
                    at,
                    Notice(
                        row["id"],
                        asker,
                        outcome,
                        item,
                        _text(row, outcome, winner if _usable(winner, now) else None),
                    ),
                )
            )
    return [n for _at, n in sorted(out, key=lambda x: x[0])]


def _marker(repo: Path, note: Notice) -> Path:
    return Path(repo) / MARKERS / safe_filename(f"{note.ask}-{note.outcome}", repl="_", max=120)


def unsent(repo: Path, notes: list[Notice], st, cfg) -> list[Notice]:
    """The ones no message has carried yet, without those whose answer nobody can be shown to
    have given. That proof is read (from a harness transcript) only here, for a notice that is
    new, never for each ask `owed` looks at."""
    rows = asks_of(st)
    new = [n for n in notes if not _marker(repo, n).exists()]
    return [n for n in new if _believed(rows, rows.get(n.ask), cfg)]


def _believed(rows: dict[str, dict[str, Any]], row: dict[str, Any] | None, cfg) -> bool:
    """Whether the answer that settled ``row`` holds, or there is none to doubt: a hand-written
    event must not send its asker, or the asker of a request it closed, to spend it
    (Ba51d7f6f4d). A standing rule's answer to an equivalent request is no person's and no forgery."""
    if row is not None and row["state"] == SUPERSEDED:
        closed, row = row, rows.get(row.get("superseded_by", ""))
        if row is None or row["state"] != ANSWERED or row["outcome"] != APPROVED:
            return False  # only an approval closes an equivalent request
        if not same_command_request(closed, row):
            return False
    if row is None or row["state"] != ANSWERED:
        return True
    # a standing rule's own record claims no person and no other channel (`record_policy`)
    if row["policy"] and not row["human"] and row["via"] == row["source"] == "policy":
        return True
    return not unproven(row, cfg)


def mark(repo: Path, note: Notice) -> None:
    """``note`` reached its asker (or was carried to it by other means)."""
    atomic_write(_marker(repo, note), "sent")


def _in_inbox(repo: Path, cfg, note: Notice) -> bool:
    """Whether the inbox already holds this notice, pending (unexpired) or delivered. Its first
    clause names the ask and the outcome; a message cut inside that clause identifies neither, so
    it never counts: a repeat is harmless, a swallowed notice is not."""
    head = note.text.partition(":")[0]
    held = [
        *IB.pending(repo, note.agent, ttl_s=cfg.lease.inbox_ttl_s),
        *IB.delivered(repo, note.agent),
    ]
    return any(m.reason == REASON and m.text.startswith(head) for m in held)


def notify(repo: Path, cfg, st, *, agent: str = "", now: float | None = None) -> list[Notice]:
    """Put every owed message in its asker's inbox, once; the ones sent by THIS call. Raises
    OSError when the local store cannot be written."""
    notes = owed(st, cfg, agent=agent, now=now)
    if not notes:
        return []
    folder = Path(repo) / MARKERS
    folder.mkdir(parents=True, exist_ok=True)
    sent = []
    with file_lock(folder / "send.lock"):  # two callers must not both send one notice
        for note in unsent(repo, notes, st, cfg):
            if _in_inbox(repo, cfg, note):  # sent, and its marker was not written
                mark(repo, note)
                continue
            msg, _why = IB.send(
                repo,
                note.agent,
                note.text,
                reason=REASON,
                event=True,
                sender="ddflow",
                item=note.item,
                max_chars=cfg.lease.inbox_max_chars,
                max_pending=cfg.lease.inbox_max_pending,
                ttl_s=cfg.lease.inbox_ttl_s,
            )
            if msg is not None:
                mark(repo, note)
                sent.append(note)
    return sent


def _next_due(st, agent: str) -> float:
    """When the earliest still-pending ask (of ``agent``, else of anyone) runs out; inf: none."""
    now = CLOCK.wall()
    return min(
        (
            clock.epoch(r["expires_at"], default=0.0)
            for r in asks_of(st).values()
            if (not agent or r["requested_by"] == agent) and status(r, now) == PENDING
        ),
        default=float("inf"),
    )


class ExpiryWatch:
    """For a waiting loop: an ask that runs out appends no event, so the loop asks here. When
    the next pending ask is due, ``act`` is called once; it returns the state it read."""

    def __init__(self, st, agent: str, act) -> None:
        self._agent, self._act = agent, act
        self._due = _next_due(st, agent)

    def tick(self):
        """The state ``act`` read, when it ran; else None."""
        if CLOCK.wall() < self._due:
            return None
        st = self._act()
        self._due = _next_due(st, self._agent)
        return st

    def see(self, st) -> None:
        """Take a newer state: an ask filed since the watch began has its own due time."""
        self._due = min(self._due, _next_due(st, self._agent))


def telling(repo: Path, agent: str, load):
    """The `ExpiryWatch` action of a lane's own wait: read the log again and send what is owed."""

    def act():
        cfg, st = load()
        notify(repo, cfg, st, agent=agent)
        return st

    return act
