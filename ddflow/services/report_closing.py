"""What a lane's own closing report used to leave out, read from the records
(RP-closing-report-from-records): the outcomes of a gate before its last one, the reviewers that gave
no answer, the refused commands, the approvals, the bugs that were met again, and what nobody can
know from the log. `services.report` puts them into the one completion report; nothing here writes,
and no word of it comes from the model."""

from __future__ import annotations

import contextlib
import re
import shlex
from collections import Counter
from collections.abc import Callable, Iterable
from itertools import groupby
from typing import Any

from ..core.handlers.asks import APPROVAL, PENDING, asks_of, status
from ..core.outcome import NOTHING
from . import refusals as RF
from . import refusals_open as RO
from .approvals.question import record_of
from .swarm.write_place import TREES

#: What the log cannot hold, whatever was recorded: said in every report, so its silence on them is
#: not read as "none".
NOT_KNOWN = (
    "not known to the log: defects that were seen and not filed, and what was done outside ddflow "
    "and its hooks"
)
NOT_KEPT = (
    "commands that ddflow itself refused {since}: they are kept in a file of the lane's machine, and "
    "those of the forbidden-commands hook in the log"
)

BEFORE = "before the claim"
#: The events after which an item is no longer its holder's.
_GIVEN_BACK = ("lease.released", "item.completed", "item.abandoned")
_IN_WORKTREE = re.compile(re.escape(TREES) + r"/([^/\s]+)")

ON_THE_MACHINE = "`ddflow report` on the lane's machine lists them"

_OUTCOMES = ("passed", "failed", "partial", "unavailable", "skipped")


def history(events: Iterable[Any], item_id: str, chars: int) -> dict[str, list[dict[str, Any]]]:
    """gate -> every recorded outcome of it, oldest first."""
    out: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        kind, _, outcome = ev.kind.partition(".")
        if kind != "gate" or outcome not in _OUTCOMES or ev.subject != item_id:
            continue
        proof = ev.data.get("evidence")
        proof = proof if isinstance(proof, dict) else {}
        sha = proof.get("reviewed_head") or proof.get("reviewed_sha") or ""
        out.setdefault(str(ev.data.get("gate") or ""), []).append(
            {
                "at": ev.ts,
                "outcome": outcome,
                "reason": str(ev.data.get("reason") or "")[:chars],
                "model": str(proof.get("model") or ""),
                "commit": str(sha)[:7],
                "silent": [
                    {
                        "reviewer": str(r.get("reviewer") or "?"),
                        "reason": str(r.get("reason") or "")[:chars],
                    }
                    for r in (
                        *(proof.get("review_degraded") or ()),
                        *(proof.get("review_unanswered") or ()),
                    )
                    if isinstance(r, dict)
                ],
            }
        )
    return out


def _past(run: dict[str, Any]) -> str:
    who = " on ".join(x for x in (run["model"], run["commit"]) if x)
    why = ", ".join(x for x in (who, run["reason"]) if x)
    return f"{run['outcome']} ({why})" if why else run["outcome"]


def last(runs: list[dict[str, Any]]) -> str:
    """When the last outcome came, and on which commit."""
    if not runs:
        return ""
    return f" at {_when(runs[-1])}" + (f" on {runs[-1]['commit']}" if runs[-1]["commit"] else "")


def _when(run: dict[str, Any]) -> str:
    return str(run["at"])[5:16].replace("T", " ")  # month, day, hour and minute, UTC


def earlier(runs: list[dict[str, Any]], most: int) -> str:
    """The outcomes before the last one, in order, each with its time: the newest ``most``, and how
    many are left out. Equal ones in a row share their words, not their times."""
    past = runs[:-1]
    if not past:
        return ""
    cut = max(0, len(past) - max(0, most))
    left, shown = past[:cut], past[cut:]
    parts = [f"{x} at {', '.join(map(_when, rows))}" for x, rows in groupby(shown, _past)]
    if left:
        count = Counter(r["outcome"] for r in left)
        parts.insert(0, f"{len(left)} earlier: " + ", ".join(f"{o} {n}" for o, n in count.items()))
    return "before that: " + "; ".join(parts)


def silent(gates: list[dict[str, Any]]) -> list[str]:
    """The reviewers that were asked and gave no answer, once per gate, reviewer and reason."""
    rows = (
        f"{g['gate']}: reviewer {s['reviewer']} gave no answer ({s['reason'] or 'no reason kept'})"
        for g in gates
        for run in g["history"]
        for s in run["silent"]
    )
    return list(dict.fromkeys(rows))


def refused(repo: Any, events: Any, start: str, inside: RO.Inside) -> tuple[list[RO.Refused], str]:
    """(what was refused of the lane, what is missing of it). ``inside`` says which time and agent
    are of its run, which began at ``start``; the second is "" when the store was kept for all of the
    run, else how much of it nobody can tell."""
    guards = RO.of_guards(events, inside)
    kept = RF.store(repo).read()
    if kept is None:
        return RO.settled(guards, events, inside), NOT_KEPT.format(since="were not recorded here")
    rows = RO.settled([*guards, *RO.of_ddflow(kept.rows, inside)], events, inside)
    gaps = []
    if start and kept.since > start:
        older = f" ({kept.dropped} older ones, of any agent, were dropped)" if kept.dropped else ""
        gaps.append(f"are recorded here only since {kept.since[:19]}{older}")
    if kept.unread:
        gaps.append(f"are listed but for {kept.unread} row(s) that cannot be read")
    return rows, NOT_KEPT.format(since=" and ".join(gaps)) if gaps else ""


def _words(line: str) -> list[str]:
    """The words of a line that may have been cut inside a quote: that one stays one word."""
    for end in ("", "'", '"'):
        with contextlib.suppress(ValueError):
            return shlex.split(line + end)
    return []


def _about(command: str, known: dict[str, str]) -> str:
    """The item a refused line is about, "" when it names none: the first word that is an item, or a
    bug with a fix task (``known``: id -> item); the `id` or `item` of a tool call; the worktree of
    a blocked edit. A text that mentions an item is not about it."""
    if not command.startswith("ddflow"):
        words = _IN_WORKTREE.findall(command)
    elif command.startswith("ddflow_"):  # its arguments are not quoted
        words = [w.partition("=")[2] for w in command.split() if w.startswith(("id=", "item="))]
    else:
        words = _words(command)
    return next((known[w] for w in words if w in known), "")


def _free_since(events: Iterable[Any], who: str, start: str) -> str | None:
    """Since when ``who`` held no item at ``start``: "" for ever, None when it held one."""
    held: set[str] = set()
    since = ""
    for ev in events:
        if ev.ts >= start:
            continue
        if ev.kind == "lease.acquired" and ev.data.get("holder") == who:
            held.add(ev.subject)
        elif ev.kind in _GIVEN_BACK and ev.subject in held:
            if ev.data.get("holder", who) == who:
                held.remove(ev.subject)
                since = ev.ts
    return None if held else since


def refused_before(
    repo: Any, events: Any, st: Any, item_id: str, who: str, inside: RO.Inside
) -> list[RO.Refused]:
    """What was refused of ``who`` before its first claim of the item, and is of no other item: the
    commands that name it, and the edits that were blocked while ``who`` held nothing. A record of
    that time or of the run (``inside``) settles one."""
    claims = (ev for ev in events if ev.kind == "lease.acquired" and ev.subject == item_id)
    start = next((ev.ts for ev in claims if ev.data.get("holder") == who), "")
    if not start:
        return []
    known = {b.id: b.fix_task for b in st.bugs.values() if b.fix_task} | {i: i for i in st.items}
    free = _free_since(events, who, start)

    def early(ts: str, agent: str) -> bool:
        return agent == who and ts < start

    def mine(r: RF.Refusal) -> bool:
        if r.outcome == RF.DRAFTED:
            return False
        about = _about(r.command, known)
        edit = not r.command.startswith("ddflow")
        return about == item_id or (not about and edit and free is not None and r.at > free)

    kept = RF.store(repo).read()
    rows = [r for r in RO.of_guards(events, early) if _about(r.command, known) == item_id]
    rows += RO.of_ddflow(filter(mine, kept.rows if kept else ()), early)
    return RO.settled(rows, events, lambda ts, agent: early(ts, agent) or inside(ts, agent))


def tell(rows: Iterable[RO.Refused]) -> list[str]:
    """Each refusal with its id, what settled it and how often it came."""
    out = []
    for r in rows:
        often = f" ({r.times} times)" if r.times > 1 else ""
        out.append(f"{r.said}{often} [{r.id}, {r.settled or 'not settled'}]")
    return out


def not_settled(rows: Iterable[RO.Refused]) -> list[str]:
    return [
        f"{'draft of a bug' if r.draft else 'refusal'} {r.id} was not settled by the lane"
        for r in rows
        if not r.settled
    ]


def commands(rows: Iterable[RO.Refused]) -> int:
    """How many commands were refused, each time counted."""
    return sum(r.times for r in rows if not r.draft)


def number(rows: list[RO.Refused], before: Iterable[RO.Refused] = ()) -> str:
    """What a report that goes into the log says of the refusals kept on the machine: those of the
    run, and those ``before`` the claim."""
    here = [r for r in rows if r.kept_here and not r.draft]
    drafts = sum(r.times for r in rows if r.kept_here and r.draft and not r.settled)
    said = []
    if here:
        many, still = sum(r.times for r in here), sum(r.times for r in here if not r.settled)
        ends = f", {still} not settled" if still else ""
        said.append(f"{many} command(s) that ddflow refused{ends}")
    if early := commands(r for r in before if r.kept_here):
        said.append(f"{early} command(s) that ddflow refused {BEFORE}")
    if drafts:
        said.append(f"{drafts} draft(s) of a bug never filed")
    return f"{' and '.join(said)}: {ON_THE_MACHINE}" if said else ""


def helpers_out(events: Iterable[Any], item_id: str, inside: RO.Inside) -> list[str]:
    """The jobs of the run that ended with exit 2: a helper that could not do its work. A ddflow
    command says so itself, as the outcome of its gate."""
    started: dict[str, Any] = {}
    out = []
    for ev in events:
        if ev.kind == "job.started":
            started[ev.subject] = ev.data
        data = started.get(ev.subject, {}) if ev.kind == "job.ended" else {}
        command = " ".join(str(data.get("command") or "").split())
        mine = data.get("item") == item_id and inside(ev.ts, ev.agent)
        if mine and ev.data.get("exit_code") == NOTHING and not command.startswith("ddflow "):
            note = " ".join(str(ev.data.get("note") or "").split())
            out.append(
                f"job {ev.subject} ({command}) ended unavailable" + (f": {note}" if note else "")
            )
    return out


def approvals(st: Any, item_id: str, inside: Callable[[str, str], bool]) -> list[str]:
    """The approvals asked in the run or for the item, who answered, and whether one was spent."""
    out = []
    for row in asks_of(st).values():
        canon = record_of(row)
        if row["type"] != APPROVAL or not (
            canon.get("item") == item_id or inside(row["requested_at"], row["requested_by"])
        ):
            continue
        state = status(row)
        said = row["outcome"] or state
        by = f" by {row['answered_by']}" if row["answered_by"] and state != PENDING else ""
        what = " ".join(x for x in (row["verb"], str(canon.get("target") or "")) if x)
        spent = ", spent" if row["used"] else ""
        out.append(f"approval {row['id']} ({what}): {said}{by}{spent}")
    return out


def matched(
    events: Iterable[Any], st: Any, inside: Callable[[str, str], bool], cap: int
) -> list[dict[str, Any]]:
    """The bugs already on record that the lane met again and added to, instead of filing."""
    ids = dict.fromkeys(
        ev.subject
        for ev in events
        if ev.kind == "record.extended" and ev.subject in st.bugs and inside(ev.ts, ev.agent)
    )
    bugs = (st.bugs[i] for i in ids)
    return [{"id": b.id, "title": (b.title or b.summary)[:cap], "open": b.open} for b in bugs]
