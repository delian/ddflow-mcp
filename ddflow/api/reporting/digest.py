"""`ddflow digest`: what waits on the operator, one fold (B-digest-route-names-missing-command, OD-cli).

The queue is `services/digest/queue.build`, its words are `services/digest/render`. By default only what a
person must answer is listed (D-OD-Q2); `--all` adds what a lead can do. `--ask ID` is the exact question
to put to the operator. Read-only: nothing here writes an event or answers anything.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.handlers.asks import PENDING, asks_of, status
from ...services import mainwatch as MW
from ...services.approvals import harness as H
from ...services.digest import queue as DQ
from ...services.digest import render as R
from ...services.digest.entry import Entry, Facts
from ...services.digest.sources import OPERATOR
from .._base import _load

KIND = "digest"
OWNERS = ((OPERATOR, "for you"), ("lead", "for a lead"))


def _ask_request(cfg, st, entry: Entry, row: dict[str, Any]) -> O.Outcome:
    """A waiting request or question in its own words: it is attested against those and no others."""
    way = f"ddflow approvals ask {row['id']}"
    if not cfg.approvals.accept_harness or row["min_level"] > H.LEVEL:
        return O.refused(KIND, f"{row['id']} is not answered in a dialog: `{way}` says how it is")
    body = H.payload(row, cfg, state=st)
    text = (
        "Put this question to the operator unaltered:\n"
        + json.dumps(body, indent=2, ensure_ascii=False)
        + f"\nThen record their answer: `ddflow approvals attest {row['id']}`. In plain chat instead: "
        f"`{way}`."
    )
    return O.ok(KIND, id=entry.id, entries=[entry.as_dict()], input=body, text=text)


def _ask(cfg, st, queue: DQ.Queue, ask: str, now: float) -> O.Outcome:
    entry = next((e for e in queue.entries if e.id == ask), None)
    if entry is None:
        text = f"no queue entry {ask!r}"
        return O.nothing(KIND, f"{text}; run `ddflow digest` for the queue", id=ask, text=text)
    if entry.owner != OPERATOR:
        return O.refused(
            KIND, f"{ask} is a lead's to do, not a question for the operator: `{entry.command}`"
        )
    row = asks_of(st).get(ask.partition(":")[2])
    if row is not None and status(row, now) == PENDING:
        return _ask_request(cfg, st, entry, row)
    body = R.question(entry)
    text = (
        "Put this question to the operator unaltered:\n"
        + json.dumps(body, indent=2, ensure_ascii=False)
        + f"\nThen record what they said, in their words. How: {entry.answer or 'with'}"
        + (f": `{entry.command}`" if entry.command else "")
        + "\nTheir answer to this dialog proves nothing later. Where proof is needed, file it with "
        "`ddflow approvals question` first."
    )
    return O.ok(KIND, id=ask, entries=[entry.as_dict()], input=body, text=text)


def _queue_text(queue: DQ.Queue, shown: list[Entry], lead: int, every: bool) -> str:
    lines = [f"# {R.headline(shown) or 'nothing waits for you'}"]
    if lead and not every:
        lines.append(f"{lead} more for a lead: `ddflow digest --all`")
    for owner, label in OWNERS:
        if owned := [e for e in shown if e.owner == owner]:
            lines += [
                "",
                f"## {label} ({len(owned)})",
                *(x for e in owned for x in R.entry_lines(e)),
            ]
    for label, items in (("gaps", queue.gaps), ("notes", queue.notes)):
        if items:
            lines += ["", f"{label}:", *(f"  {i}" for i in items)]
    return "\n".join(lines) + "\n"


def digest_queue(
    repo: Path,
    *,
    ask: str = "",
    every: bool = False,
    only_queue: bool = False,
    since: str = "",
    away: bool = False,
    agent: str = "",
) -> O.Outcome:
    """What waits on the operator (``every``: on a lead too), or the question for the one entry
    ``ask``. Below it, unless ``only_queue``: the phases with their estimates, what is next and what
    happened ``since``. ``only_queue`` answers exit 2 when nothing is listed. ``away``: the report on
    the last away window instead (or on the time ``since``), short unless ``every``, exit 2 when there
    was none."""
    if away and (ask or only_queue):
        said = "`--away` is a report of its own: it goes with `--since` and `--all` only"
        return O.refused(KIND, said)
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    if away:
        report = importlib.import_module("ddflow.api.reporting.digest_away")
        try:
            return report._away(repo, log, cfg, st, now, since=since, every=every, agent=agent)
        except ValueError as exc:
            return O.failed(KIND, str(exc))
    queue = DQ.build(st, cfg, now, Facts(main=MW.current(repo, cfg, st, live_remote=False)))
    if ask:
        return _ask(cfg, st, queue, ask, now)
    mine = list(queue.for_operator())
    shown = list(queue.entries) if every else mine
    lead = len(queue.entries) - len(mine)
    data: dict[str, Any] = {
        "headline": R.headline(mine),
        "entries": [e.as_dict() for e in shown],
        "operator": len(mine),
        "lead": lead,
        "gaps": list(queue.gaps),
        "notes": list(queue.notes),
        "text": _queue_text(queue, shown, lead, every),
    }
    if only_queue:
        return O.ok(KIND, **data) if shown else O.nothing(KIND, "nothing waits for you", **data)
    # loaded here: `status` reads this module and needs none of the engines behind the figures
    full = importlib.import_module("ddflow.api.reporting.digest_full")
    try:
        rest = full._below(repo, log, cfg, st, queue, since=since, agent=agent)
    except ValueError as exc:
        return O.failed(KIND, str(exc))
    return O.ok(KIND, **{**data, **rest, "text": data["text"] + rest["text"]})


def waiting_line(repo: Path, cfg, st, main) -> dict[str, Any] | None:
    """For `status`: how many entries wait for the operator and the oldest, None when none does."""
    queue = DQ.build(st, cfg, CLOCK.wall(), Facts(main=main))
    mine = queue.for_operator()
    first = R.oldest(mine)
    if first is None:
        return None
    return {
        "waiting": len(mine),
        "oldest": first.id,
        "oldest_age_s": round(first.age_s),
        "text": R.headline(mine),
    }
