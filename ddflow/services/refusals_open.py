"""The refusals of a lane's run, and which of them a record of that lane settles
(RP-refusals-asked-at-the-end).

A refusal has a short id made of what was refused and why, so equal ones are one. It is settled when
the lane files or matches a bug that names it (by the id, or in its own words: the refused command,
or a stretch of the reason), files a task with the id, or writes a note with the id that says why it
was right. Pure: a function of the log and of what the store kept."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ..core.textsim import digest
from . import forbidden as FB
from . import refusals as RF

Inside = Callable[[str, str], bool]

#: A record that names a refusal -> how the report says so.
_FILED = {"bug.found": "filed as", "task.added": "filed as", "record.extended": "matched to"}
#: So many words of a reason in a row are no coincidence.
WORDS = 8
_HOOK = "the forbidden-commands hook"
#: Who wrote a guard's note, when it is not the hook of a harness.
_GUARDS = {"lane-plugin": "the lane's plugin", "runner": "the test-runner guard"}


@dataclass
class Refused:
    id: str
    said: str  #: what was refused and why, as the report tells it
    command: str
    reason: str
    kept_here: bool  #: from the file of this machine, so never written into the log
    guarded: bool = False  #: by a guard, whose reason is a word or two
    times: int = 1
    settled: str = ""  #: by what, "" when nothing of the lane's run names it


def ident(command: str, reason: str) -> str:
    return "RF" + digest(command, reason)[:8]


def of_guards(events: Iterable[Any], inside: Inside) -> list[Refused]:
    """What the guards of the harness refused: they write it into the log themselves."""
    out = []
    for ev in events:
        source = str(ev.data.get("source") or "") if ev.kind == "session.note" else ""
        if not source.startswith(FB.SOURCE) or not inside(ev.ts, ev.agent):
            continue
        text = str(ev.data.get("text") or "")
        guard = _GUARDS.get(source.partition(":")[2], _HOOK)
        command = text.partition("`")[2].rpartition("`")[0]
        said = f"refused by {guard}: {text}"
        out.append(
            Refused(ident(text, ""), said, command or text, text.rpartition("`")[2], False, True)
        )
    return out


def of_ddflow(rows: Iterable[RF.Refusal], inside: Inside) -> list[Refused]:
    out = []
    for r in rows:
        if inside(r.at, r.agent):
            said = f"{r.outcome.capitalize()} `{r.command}`" + (f": {r.reason}" if r.reason else "")
            out.append(Refused(ident(r.command, r.reason), said, r.command, r.reason, True))
    return out


def _settling(events: Iterable[Any], inside: Inside) -> list[tuple[str, str, str]]:
    """(how, by which record, its text) of each record of the lane that may name a refusal."""
    out = []
    for ev in events:
        if not inside(ev.ts, ev.agent):
            continue
        said = " ".join(
            str(ev.data.get(k) or "")
            for k in ("title", "summary", "text", "body", "found_evidence")
        )
        if ev.kind in _FILED:
            out.append((_FILED[ev.kind], ev.subject, said))
        elif ev.kind == "session.note" and not (
            "final_report_run" in ev.data or str(ev.data.get("source") or "").startswith(FB.SOURCE)
        ):
            out.append(("", "", said))
    return out


def settled(found: list[Refused], events: Iterable[Any], inside: Inside) -> list[Refused]:
    """``found`` with equal ones counted, each with what settles it. A record comes before a note."""
    one: dict[str, Refused] = {}
    for r in found:
        if r.id in one:
            one[r.id].times += 1
        else:
            one[r.id] = r
    said = _settling(events, inside) if one else []
    tasks = {ev.subject for ev in events if ev.kind == "task.added"} if one else set()
    for r in one.values():
        by = [
            f"{how} {rid}"
            for how, rid, text in said
            if how and (r.id in text or (rid not in tasks and names(text, r)))
        ]
        why = [_reason(text, r.id) for how, _rid, text in said if not how and r.id in text]
        r.settled = next(iter(by), "") or next((f"the lane's reason: {w}" for w in why if w), "")
    return list(one.values())


def _plain(text: str) -> str:
    return " ".join(text.lower().split())


def names(text: str, r: Refused) -> bool:
    """Whether the ``text`` of a record is about ``r``."""
    if r.id in text:
        return True
    said, command, why = _plain(text), _plain(r.command), _plain(r.reason).split()
    if " " in command and command in said:
        return True
    return any(" ".join(why[i : i + WORDS]) in said for i in range(len(why) - WORDS + 1))


def _reason(text: str, rid: str) -> str:
    return " ".join(text.replace(rid, " ").split()).strip(" :-,.")
