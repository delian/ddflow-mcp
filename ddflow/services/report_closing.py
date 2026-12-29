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
    "commands that ddflow itself refused were not recorded: only those of the forbidden-commands "
    "hook are listed"
)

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


def earlier(runs: list[dict[str, Any]], most: int) -> str:
    """The outcomes before the last one, in order; the newest ``most``, and how many are left out."""
    past = runs[:-1]
    if not past:
        return ""
    left, shown = past[:-most], past[-most:]
    same = ((x, len(list(rows))) for x, rows in groupby(map(_past, shown)))
    parts = [f"{x} ({n} times)" if n > 1 else x for x, n in same]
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


def refused(repo: Any, cfg: Any, inside: Callable[[str, str], bool]) -> list[str] | None:
    """What ddflow refused of the lane (``inside`` says which time and agent are its run's); None
    when no store ever kept refusals."""
    rows = RF.store(repo, cfg).read()
    if rows is None:
        return None
    return [
        f"Refused `{r.command}`: {r.reason}" if r.reason else f"Refused `{r.command}`"
        for r in rows
        if inside(r.at, r.agent)
    ]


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
