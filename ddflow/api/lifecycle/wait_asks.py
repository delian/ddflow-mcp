"""`wait --asks`: an idle control session learns at once that a lane needs a person
(HYB-question-relay). It returns when an approval or question from one of the caller's lanes is
open, or when an answered question has no running asker left to read it. No daemon: run it in the
background and its exit is the wake. The resume token names what was already reported, so the next
call returns only for something new; the loop is the shared, bounded one of `wait_approval`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.handlers.asks import SUPERSEDED, WITHDRAWN, asks_of
from ...services import waits as WT
from ...services import watch as WK
from ...services.approvals import question as Q
from ...services.approvals import view as V
from ...services.approvals import wake as AW
from ...services.lanes import registry as REG
from ...services.spawn import notify as NT
from .. import controllers as CA
from .._base import _load, events_of
from ..approvals_question import lane_entry, resume_call
from ..ask_wake import ring
from .wait_approval import _bounded, _call_cap, _keep_alive, _poll, _timed_load

MINE, ALL = "mine", "all"
CHOICES = (MINE, ALL)


def _running(repo: Path, agent: str, holders: set[str], now: float) -> bool:
    """A supervised lane by its supervisor; any other agent by a live lease it holds."""
    e = lane_entry(repo, agent)
    return REG.live(e, now) if e is not None else agent in holders


def _settled(st, row: dict[str, Any]) -> bool:
    """An expired ask about an item that is finished needs nobody any more. One whose item is
    still open stays listed: no clock retires an undecided question or approval."""
    item = st.items.get(str(Q.record_of(row).get("item") or "") or row["subject"])
    return item is not None and item.terminal


def _kind(repo: Path, row: dict[str, Any], holders: set[str], now: float, seen: set[str]) -> str:
    """Why this ask needs the control session: ``approval`` or ``question`` (a person must
    answer: only an unanswered, unexpired ask wakes a watch), ``answered`` (its asker stopped
    before reading the answer), ``expired`` (a stopped asker's question or approval ran out
    unanswered), or "". The last two follow up an ask this watch already reported as open
    (``seen``, from its token): old answered and expired asks are history, not news
    (B22ab9de6d8)."""
    state = V.status(row, now)
    if state == "pending":
        return "" if row["bot_answerable"] else row["type"]
    if f"{row['id']}:{row['type']}" not in seen:
        return ""
    if _running(repo, row["requested_by"], holders, now):
        return ""
    if state == "answered" and row["used"] < row["uses"]:  # nobody has read or spent it
        return "answered"
    return "expired" if state == "expired" and not row["bot_answerable"] else ""


def _next(repo: Path, row: dict[str, Any], kind: str) -> str:
    if kind == "answered":
        return resume_call(repo, row)
    if kind == "expired":
        return (
            f"nobody answered before it expired: ask the operator yourself (`ddflow approvals "
            f"show {row['id']}`), then resume or reassign {row['requested_by']}'s work"
        )
    return f"`ddflow approvals ask {row['id']}`, then `ddflow approvals attest {row['id']}`"


def _open_asks(
    repo: Path, st, cfg, log, which: str, now: float, seen: set[str]
) -> list[dict[str, Any]]:
    """The asks that need ``me``, oldest first: those of the lanes it started (``mine``), or of
    every agent (``all``). An asker whose owner is unknown (its registry entry unreadable, or
    pruned after it ended, and no launch directive) is shown rather than lost; one whose record
    names another session is not. Neither lists what a user-run session keeps to its own user."""
    me = log.agent_id
    holders = {lz.holder for lz in st.active_leases(now, cfg.lease.grace_s).values()}
    rows = [(r, k) for r in asks_of(st).values() if (k := _kind(repo, r, holders, now, seen))]
    rows = [(r, k) for r, k in rows if k != "expired" or not _settled(st, r)]
    rows = [(r, k) for r, k in rows if r["requested_by"] != me]
    theirs = CA.users_own(cfg, log, {r["requested_by"] for r, _ in rows})
    rows = [(r, k) for r, k in rows if r["requested_by"] not in theirs]
    if which == MINE and rows:
        agents = {r["requested_by"] for r, _ in rows}
        masters = NT.masters_of(repo, events_of(st) or (), agents)
        rows = [
            (r, k)
            for r, k in rows
            if masters.get(r["requested_by"], NT.UNREADABLE) in (me, NT.UNREADABLE)
        ]
    return [
        {
            "id": r["id"],
            "kind": k,
            "lane": r["requested_by"],
            "subject": Q.flat(r["subject"])[:120],
            "mark": f"{r['id']}:{k}",
            "next": _next(repo, r, k),
        }
        for r, k in sorted(rows, key=lambda x: x[0]["requested_at"])
    ]


def _kept(st, seen: set[str]) -> set[str]:
    """The marks of earlier reports that must outlive a pass that did not list them: an ask
    reported open can be answered or expire while its lane still runs, and its follow-up is owed
    when the lane stops. Marks of asks that are gone, withdrawn, superseded, read or settled leave the token,
    so it stays small."""
    asks = asks_of(st)
    kept = set()
    for mark in seen:
        row = asks.get(mark.partition(":")[0])
        if row is not None and not (row["state"] in (SUPERSEDED, WITHDRAWN) or row["used"]):
            if not _settled(st, row):
                kept.add(mark)
    return kept


def _line(r: dict[str, Any]) -> str:
    what = {"approval": "approval asked", "question": "question asked"}.get(r["kind"], r["kind"])
    return f"{r['id']}  {what} by {r['lane']} ({r['subject']}): {r['next']}"


def _resuming(repo: Path, agent: str):
    """The expiry action of the control session's watch: tell, and resume what ended."""

    def act():
        ring(repo)
        return _load(repo, agent)[2]

    return act


def _wants_asks(asks: str, token: str) -> bool:
    """Whether a wait is this watch: asked for by name, or by the token of an earlier one."""
    return bool(asks or (token and "asks" in (WK.decode_wait(token) or {})))


def _wait_asks(
    repo: Path,
    which: str,
    *,
    others: tuple[Any, ...],
    token: str,
    timeout_s: float | None,
    poll_s: float | None,
    max_s: float | None,
    agent: str,
    on_progress,
    began: float | None = None,
) -> O.Outcome:
    """Block until an ask that was not reported yet needs the caller. Exit 0 names each with its
    next command, exit 2 is the deadline; both carry the token that resumes the watch."""
    carried = WK.decode_wait(token) if token else {}
    which = which or (carried or {}).get("asks", "")
    poll = WT.POLL_S if poll_s is None else float(poll_s)
    bad = ""
    if carried is None:
        bad = "that is not a wait token"
    elif which not in CHOICES:
        bad = f"asks is one of {', '.join(CHOICES)}, not {which!r}"
    elif any(others):
        bad = "asks is what to wait on instead of an item, phase, globs, lease, approval or job"
    elif _bounded(timeout_s, max_s)[0] < 0 or poll <= 0:
        bad = "timeout and max-s must be >= 0 and poll > 0 seconds"
    if bad or carried is None:
        return O.failed("wait", bad, **_body([], 0.0, token))
    ring(repo)  # an ended lane an answer or a clock left waiting is resumed (RA-answered-wake)
    held, cost, started = _timed_load(repo, agent, CLOCK, began)
    log, cfg, st = held
    expiry = AW.ExpiryWatch(st, "", _resuming(repo, agent))
    timeout, _capped = _bounded(timeout_s, max_s, _call_cap(cfg))
    seen = set(carried.get("seen", []))

    def look(st) -> tuple[list[dict[str, Any]], str]:
        expiry.see(st)
        rows = _open_asks(repo, st, cfg, log, which, CLOCK.wall(), seen)
        marks = sorted({r["mark"] for r in rows} | _kept(st, seen))
        return [r for r in rows if r["mark"] not in seen], WK.encode_wait(
            {"asks": which, "seen": marks}
        )

    def result(new: list[dict[str, Any]], resume: str, waited: float) -> O.Outcome:
        data, again = _body(new, waited, resume), f"`ddflow wait --token {resume}`"
        if new:
            data["advice"] = "\n".join([*map(_line, new), f"Then go on watching: {again}"])
            return O.ok("wait", **data)
        return O.nothing(
            "wait", f"No new question or approval after {round(waited)}s. Go on: {again}", **data
        )

    new, resume = look(st)
    if new or timeout == 0:
        return result(new, resume, 0.0)
    (on_progress or (lambda _msg: None))(f"watching for asks (up to {round(timeout)}s)")
    keep_alive = _keep_alive(log, cfg, st)
    deadline = started + timeout
    for _cfg, st in _poll(held, cost, deadline, poll, keep_alive, repo, agent, CLOCK):
        new, resume = look(expiry.tick() or st)
        if new:
            break
    return result(new, resume, CLOCK.monotonic() - started)


def _body(new: list[dict[str, Any]], waited: float, token: str) -> dict[str, Any]:
    return {
        "item": "",
        "phase": "",
        "asks": new,
        "woke": bool(new),
        "waitable": True,
        "ready": [r["id"] for r in new],
        "waiting_on": [],
        "freed_by": [],
        "blocked": [],
        "waited_s": round(waited),
        "holders": [],
        "wake": {"reason": "ready" if new else "timeout", "token": token, "messages": []},
    }
