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


def _stopped(repo: Path, st, log, e: REG.Entry) -> str | None:
    """How ``e``'s last run ended, when it has ended and its item is still open; else None."""
    if e.state not in (REG.ENDED, REG.FAILED) or REG.live(e, CLOCK.wall()):
        return None
    item = st.items.get(e.item)
    if item is None or not item.is_work or item.terminal:
        return None
    return str(EN.ended_by_lane(log.read_all()).get(e.lane, ("", {}))[1].get("class") or "")


def _resume(repo: Path, cfg, e: REG.Entry, messages: list[IB.Message], late: list[W.Notice]) -> str:
    """Resume ``e`` with what became of its asks (``late``: what its full inbox could not take);
    the line that says what happened."""
    told = " ".join([*(m.text for m in messages), *(n.text for n in late)])
    task = f"You ended while waiting on the operator. {told} Then continue and finish the item."
    got = spawn_run.resume(repo, e.lane, task=task, agent=e.master)
    again = f"ddflow spawn resume {e.lane}"
    if got.exit == O.OK:
        IB.take(
            repo,
            e.holder or e.lane,
            ttl_s=cfg.lease.inbox_ttl_s,
            retain_s=cfg.lease.inbox_retain_s,
            ids=frozenset(m.id for m in messages),  # not one that arrived meanwhile
        )
        for note in late:
            W.mark(repo, note)
        return f"resumed lane {e.lane} on {e.item}: it ended waiting and now has the outcome"
    why = " ".join(str(got.reason or "refused").split())[:200]
    REG.update(repo, e.lane, detail=f"its ask was settled; the resume was refused ({why}): {again}")
    return f"lane {e.lane} ended waiting and was not resumed ({why}); once that is fixed: {again}"


def _wake_lane(repo: Path, cfg, st, log, who: str) -> str:
    """Resume the ended lane ``who`` writes as if it has not seen an outcome; "" when there is
    nothing to say."""
    messages = _unseen(repo, cfg, who)
    late = W.unsent(repo, W.owed(st, cfg, agent=who), st, cfg)
    if not (messages or late):
        return ""
    e = _entry_of(repo, who)
    ended = None if e is None else _stopped(repo, st, log, e)
    if ended is None:
        return ""
    if ended not in (EN.UNFINISHED, EN.NO_RESULT):  # stopped, crashed, out of quota: not ours
        return (
            f"lane {e.lane} ended {ended or 'unknown'} and is not resumed for an answer: "
            f"when that is settled, ddflow spawn resume {e.lane}"
        )
    return _resume(repo, cfg, e, messages, late)


def ring(repo: Path, *, asker: str = "", agent: str = "") -> list[str]:
    """Send every owed message, then resume the ended lanes that have not seen theirs (only
    ``asker``'s when named). Returns one line per lane spoken of. Never raises for a full disk or
    an unreadable inbox: the caller's answer is already in the log."""
    repo = Path(repo)
    try:
        log, cfg, st = _load(repo, agent)
        W.notify(repo, cfg, st)
        if not (cfg.wake.approval and cfg.wake.resume_ended):
            return []
        askers = [asker] if asker else sorted({n.agent for n in W.owed(st, cfg)})
        return [line for who in askers if (line := _wake_lane(repo, cfg, st, log, who))]
    except (OSError, ValueError) as exc:
        return [f"the asker could not be woken: {exc}; `ddflow wait --asks` retries"]


def after_end(repo: Path, e: REG.Entry) -> bool:
    """The supervisor's call once lane ``e`` ended: whether it was resumed for an ask answered
    while it ran and that it never saw."""
    who = e.holder or e.lane
    ring(repo, asker=who, agent=who)
    now = REG.read(repo, e.lane)
    return now is not None and now.resumes > e.resumes
