"""What a lane's own closing report used to leave out, read from the records
(RP-closing-report-from-records): the outcomes of a gate before its last one, the reviewers that gave
no answer, the refused commands, the approvals, the bugs that were met again, and what nobody can
know from the log. `services.report` puts them into the one completion report; nothing here writes,
and no word of it comes from the model."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from itertools import groupby
from typing import Any

from ..core.handlers.asks import APPROVAL, PENDING, asks_of, status
from . import refusals as RF
from .approvals.question import record_of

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
                    for r in proof.get("review_degraded") or ()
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


def counted(lines: Iterable[str]) -> list[str]:
    """Each line once, in order, with how often it came."""
    return [f"{x} ({n} times)" if n > 1 else x for x, n in Counter(lines).items()]


def refused(repo: Any, start: str, inside: Callable[[str, str], bool]) -> tuple[list[str], str]:
    """(what ddflow refused of the lane, what is missing of it). ``inside`` says which time and
    agent are of its run, which began at ``start``; the second is "" when the store was kept for all
    of the run, else how much of it nobody can tell."""
    kept = RF.store(repo).read()
    if kept is None:
        return [], NOT_KEPT.format(since="were not recorded here")
    rows = [
        f"{r.outcome.capitalize()} `{r.command}`" + (f": {r.reason}" if r.reason else "")
        for r in kept.rows
        if inside(r.at, r.agent)
    ]
    gaps = []
    if start and kept.since > start:
        older = f" ({kept.dropped} older ones, of any agent, were dropped)" if kept.dropped else ""
        gaps.append(f"are recorded here only since {kept.since[:19]}{older}")
    if kept.unread:
        gaps.append(f"are listed but for {kept.unread} row(s) that cannot be read")
    return rows, NOT_KEPT.format(since=" and ".join(gaps)) if gaps else ""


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
