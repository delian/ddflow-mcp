"""The wake of an asker whose ask was settled, for the callers that may also resume it.

`services/approvals/wake` derives who is owed a message and sends it. This adds the second half
(RA-answered-wake): an asker that is a SUPERVISED lane which ended with its item unfinished
cannot read an inbox, so its session is resumed (`ddflow spawn resume`, with every refusal that
verb has) and told there. Called after an answer, after a lane ends, and by `wait --asks`."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import inbox as IB
from ..services.approvals import wake as W
from ..services.lanes import ended as EN
from ..services.lanes import registry as REG
from . import spawn_run
from ._base import _load


def _unseen(repo: Path, cfg, agent: str) -> list[IB.Message]:
    pending = IB.pending(repo, agent, ttl_s=cfg.lease.inbox_ttl_s)
    return [m for m in pending if m.reason == W.REASON]


def _entry_of(repo: Path, agent: str) -> REG.Entry | None:
    """The supervised lane that writes as ``agent``: its own name, or the holder it records."""
    e = REG.read(repo, agent)
    if e is not None and e.holder in ("", agent):
        return e
    return next((x for x in REG.entries(repo) if x.holder == agent), None)


def _waiting_lane(repo: Path, st, log, agent: str) -> REG.Entry | None:
    """``agent``'s registry entry when it is a lane that ended its run with its item still open:
    one that was stopped, crashed, ran out of quota or finished is not waiting on anyone."""
    e = _entry_of(repo, agent)
    if e is None or e.state not in (REG.ENDED, REG.FAILED) or REG.live(e, CLOCK.wall()):
        return None
    ended = EN.ended_by_lane(log.read_all()).get(e.lane, ("", {}))[1]
    item = st.items.get(e.item)
    open_item = item is not None and item.is_work and not item.terminal
    return e if ended.get("class") in (EN.UNFINISHED, EN.NO_RESULT) and open_item else None


def _resume(repo: Path, cfg, e: REG.Entry, messages: list[IB.Message]) -> str:
    """Resume ``e`` with what became of its asks; the line that says what happened."""
    told = " ".join(m.text for m in messages)
    task = f"You ended while waiting on the operator. {told} Then continue and finish the item."
    got = spawn_run.resume(repo, e.lane, task=task, agent=e.master)
    again = f"ddflow spawn resume {e.lane}"
    if got.exit == O.OK:
        IB.take(
            repo,
            e.holder or e.lane,
            ttl_s=cfg.lease.inbox_ttl_s,
            retain_s=cfg.lease.inbox_retain_s,
            only=W.REASON,
        )
        return f"resumed lane {e.lane} on {e.item}: it ended waiting and now has the outcome"
    why = " ".join(str(got.reason or "refused").split())[:200]
    REG.update(repo, e.lane, detail=f"its ask was settled; the resume was refused ({why}): {again}")
    return f"lane {e.lane} ended waiting and was not resumed ({why}); once that is fixed: {again}"


def ring(repo: Path, *, asker: str = "", agent: str = "") -> list[str]:
    """Send every owed message, then resume the ended lanes that have not seen theirs (only
    ``asker``'s when named). Returns one line per resume tried. Never raises for a full disk or an
    unreadable inbox: the caller's answer is already in the log."""
    repo = Path(repo)
    try:
        log, cfg, st = _load(repo, agent)
        W.notify(repo, cfg, st)
        if not (cfg.wake.approval and cfg.wake.resume_ended):
            return []
        askers = [asker] if asker else sorted({n.agent for n in W.owed(st, cfg)})
        lines = []
        for who in askers:
            messages = _unseen(repo, cfg, who)
            entry = _waiting_lane(repo, st, log, who) if messages else None
            if entry is not None:
                lines.append(_resume(repo, cfg, entry, messages))
        return lines
    except (OSError, ValueError) as exc:
        return [f"the asker could not be woken: {exc}; `ddflow wait --asks` retries"]


def after_end(repo: Path, e: REG.Entry) -> bool:
    """The supervisor's call once lane ``e`` ended: whether it was resumed for an ask answered
    while it ran and that it never saw."""
    who = e.holder or e.lane
    ring(repo, asker=who, agent=who)
    now = REG.read(repo, e.lane)
    return now is not None and now.resumes > e.resumes
