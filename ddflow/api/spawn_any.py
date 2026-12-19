"""`ddflow spawn wait` with no lane (AA-wait-lane-attention): block until ANY of my lanes needs me.

Reads every lane the caller started (the registry, master == caller), their `lane.ended` records
and the asks waiting for a person, hands them to the pure `services.spawn.attention.scan`, and
re-reads every `spawn.wait_poll_s` until one lane has something new (ends, ends unfinished, fails,
stalls, asks a question or an approval) or the timeout (capped by `spawn.wait_timeout_s`) passes.
Bounded, read-only, no daemon: the harness decides how to wait on the call. The cursor keeps
nothing reported twice or missed between calls. Ports as `spawn_result`: registry, event log, clock.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import clock as CK
from ..core import outcome as O
from ..services.approvals import view as AV
from ..services.lanes import ended as EN
from ..services.lanes import registry as REG
from ..services.spawn import attention as AT
from . import spawn_result as SRES
from . import spawn_run as SR
from . import spawn_settle as SS
from ._base import _load


def _entries(repo: Path) -> tuple[list[REG.Entry], list[str]]:
    """Every registry entry, and the names of the ones present but unreadable (never dropped
    silently: a lane whose state cannot be read is not "no lane")."""
    got, bad = [], []
    for name in REG._lane_names(repo):
        e, present = REG.read_checked(repo, name)
        if e is not None:
            got.append(e)
        elif present:
            bad.append(name)
    return got, sorted(bad)


def _facts(
    repo: Path, agent: str, master: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    log, _cfg, st = _load(repo, agent)
    # registry first: a lane's end record is written BEFORE its terminal registry state, so an
    # ended entry read here always has its record in the log read after it
    now = CLOCK.wall()
    rows = []
    entries, unreadable = _entries(repo)
    ends = EN.ended_by_lane(log.read_all())
    for e in entries:
        if master and e.master != master:
            continue
        state = SR._shown(e, REG.supervisor_alive(e), now)
        end_ts, end = ends.get(e.lane, ("", {}))
        # only an end record of THIS run (written after the run started) classifies it: an older
        # run's record must not make a newer run read as a success
        klass = (end or {}).get("class") if CK.epoch(end_ts, default=0.0) >= e.started_at else None
        rows.append({
            "lane": e.lane, "item": e.item, "state": state, "class": klass,
            "holder": e.holder, "ended_at": e.ended_at, "started_at": e.started_at, "supervisor_pid": e.supervisor_pid,
            "agent_alive": SS.agent_alive(e),
        })  # fmt: skip
    asks = [
        {
            "id": r["id"],
            "requested_by": r["requested_by"],
            "type": r["type"],
            "verb": r["verb"],
            "digest": r["digest"],
            "expires_at": r["expires_at"],
        }
        for r in AV.waiting_for_a_person(st)
    ]
    return rows, asks, unreadable


def _text(events: list[dict[str, Any]], running: list[str], more: int, tail: str) -> str:
    lines = [
        f"lane {e['lane']}: {e['reason']}"
        + (f" ({e['class']})" if e.get("class") else "")
        + f" (item {e['item']}); next: {e['next']}"
        for e in events
    ]
    if more:
        lines.append(f"+{more} more waiting: the next wait reports them")
    if running:
        lines.append("still running: " + ", ".join(running))
    return "\n".join(lines + ([tail] if tail else []))


def wait_any(
    repo: Path, timeout_s: Any = None, cursor: str = "", agent: str = "", master: str = ""
) -> O.Outcome:
    """The blocking call over all lanes the caller (its resolved agent id) started; `master` is unused."""
    repo = Path(repo)
    log, cfg, _st = _load(repo, agent)
    limit = SRES.wait_limit(timeout_s, cfg.spawn.wait_timeout_s)
    if limit is None:
        why = f"--timeout must be a finite number of seconds, not {timeout_s!r}"
        return O.refused("spawn.wait", why, lane={}, text=f"{why}; next: ddflow spawn wait")
    who = log.agent_id  # the registry's master is the launching agent id, never a harness id
    seen = AT.parse_cursor(cursor)
    poll = max(1, cfg.spawn.wait_poll_s)
    cap = max(1, cfg.spawn.list_rows)
    deadline = CLOCK.monotonic() + limit
    try:
        while True:
            rows, asks, bad = _facts(repo, agent, who)
            res = AT.scan(rows, asks, seen, cap=cap)
            left = deadline - CLOCK.monotonic()
            if res.events or left <= 0 or not rows:
                break
            CLOCK.sleep(min(poll, left))
    except OSError as exc:
        return O.failed("spawn.wait", f"the lane directory cannot be read: {exc}")
    if bad and not rows:
        return O.failed(
            "spawn.wait", f"lane entries present but unreadable: {', '.join(bad)}", unreadable=bad
        )
    flag = f" --seen {res.cursor}" if res.cursor else ""
    nxt = "ddflow spawn wait" + flag
    data = {
        "attention": res.events, "running": res.running, "more": res.more,
        "seen": res.cursor, "poll": nxt, "timed_out": bool(rows) and not res.events, "timeout_s": limit,
        "lanes": len(rows), "unreadable": bad,
    }  # fmt: skip
    if not rows:
        text = "no lanes: nothing to wait for; start one with `ddflow spawn --run --template T --item I`"
        return O.nothing("spawn.wait", "no lanes", text=text, lane=data)
    tail = "" if res.events else f"nothing needs attention after {limit:g}s; wait again: {nxt}"
    if res.events and (res.more or res.running):
        tail = f"wait again: {nxt}"
    if bad:
        tail += f"\nunreadable lane entries (not waited on): {', '.join(bad)}"
    text = _text(res.events, res.running, res.more, tail)
    if not res.events:
        return O.nothing("spawn.wait", "no lane needs attention yet", text=text, lane=data)
    return O.ok("spawn.wait", text=text, lane=data)


def wait(repo: Path, lane: str, timeout_s: Any, cursor: str, agent: str, master: str) -> O.Outcome:
    """`spawn wait [<lane>]`: one lane's result, or with no lane any of the caller's lanes."""
    if lane:
        return SRES.wait(repo, lane, timeout_s, agent)
    return wait_any(repo, timeout_s, cursor, agent, master)
