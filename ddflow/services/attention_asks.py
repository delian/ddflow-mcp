"""Tell the control session that a lane filed an approval or question (HYB-control-wake-on-question).

Called once, by whatever filed a NEW ask. Its readers: the lane's master (who started it) and
every agent `[wake].subscriptions` lists under ``approval``. Each gets a lane inbox message of
reason ``approval``, which wakes a `wait` or `watch` that is running and is listed at the next
`brief`, `wait` or `heartbeat` otherwise, and is woken through the machine's `[wake].sink` when
one is set that is not a line on this process's own stdout (a filing runs inside the MCP
server, whose stdout is the protocol). The message names the request and the next
command, never its text. `wait --asks` stays the list of everything still open.

Ports and adapters: no new port. The lane inbox, the lane registry (`spawn.notify.masters_of`)
and the `wake` sinks are reused; this module is a service and starts nothing itself."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.handlers.asks import QUESTION, asks_of
from . import inbox as IB
from .approvals.question import record_of
from .logview import log_view, view_events, view_state
from .spawn import notify as NT
from .wake import sinks as SINKS

#: The `[wake].subscriptions` event key.
EVENT = "approval"


def _text(row: dict[str, Any]) -> str:
    ask = row["id"]
    what = "a question" if row["type"] == QUESTION else f"approval for '{row['verb']}'"
    item = str(record_of(row).get("item") or "")
    about = f" about {item}" if item else ""
    return (
        f"Agent {row['requested_by']} asks {what} {ask}{about}. If it is still open, put it to the "
        f"operator with `ddflow approvals ask {ask}`, then `ddflow approvals attest {ask}`."
    )


def _subscribers(cfg: Config) -> set[str]:
    subs = cfg.wake.subscriptions
    return {str(a) for a, events in subs.items() if isinstance(events, list) and EVENT in events}


def _failed(log, ask: str, to: str, why: str) -> None:
    """Record a send that did not happen. A log that cannot be written loses the record only:
    the ask itself is already in it, and `wait --asks` lists it."""
    with contextlib.suppress(OSError, ValueError):
        log.append("wake.failed", ask, {"reason": EVENT, "to": to, "why": why[:200]})


def _tell(log, cfg: Config, repo: Path, row: dict[str, Any], to: str) -> None:
    ask = row["id"]
    try:
        _msg, why = IB.send(
            repo,
            to,
            _text(row),
            reason="approval",
            event=True,
            sender="ddflow",
            item=str(record_of(row).get("item") or ""),
            max_chars=cfg.lease.inbox_max_chars,
            max_pending=cfg.lease.inbox_max_pending,
            ttl_s=cfg.lease.inbox_ttl_s,
        )
    except (OSError, ValueError) as exc:  # the sink is a separate way to reach them
        why = str(exc)
    if why:
        _failed(log, ask, to, why)
    sink = cfg.wake.sink
    twice = sink == "inbox" and cfg.wake.inbox_agent == to
    if sink and sink not in SINKS.STDOUT_SINKS and not twice:
        SINKS.wake(log, cfg, repo, to, EVENT, _text(row))


@log_view()  # the events and the state are of one read
def announce(log, cfg: Config, ask_id: str) -> None:
    """Tell whoever watches over its asker that ``ask_id`` was just filed. Never raises for a
    store that cannot be written: the ask is already in the log, and `wait --asks` lists it."""
    if not cfg.wake.new_ask:
        return
    repo = Path(log.root)
    try:
        events = view_events(log)
        row = asks_of(view_state(log)).get(ask_id)
        if row is None or row["bot_answerable"] or not row["requested_by"]:
            return
        asker = row["requested_by"]
        master = NT.masters_of(repo, events, {asker}).get(asker, "")
        readers = _subscribers(cfg) | ({master} if master not in ("", NT.UNREADABLE) else set())
    except (OSError, ValueError) as exc:
        _failed(log, ask_id, "", str(exc))
        return
    for to in sorted(readers - {asker}):  # one reader's failure silences no other
        try:
            _tell(log, cfg, repo, row, to)
        except (OSError, ValueError) as exc:
            _failed(log, ask_id, to, str(exc))
