"""The refusals of a lane's run, and which of them a record of that lane settles
(RP-refusals-asked-at-the-end).

A refusal has a short id made of what was refused and why, so equal ones are one. It is settled when
the lane files or matches a bug that names it (by the id, or in its own words: the refused command,
or a stretch of the reason), files a task with the id, or writes a note that names the id, which says why
it was right. Pure: a function of the log and of what the store kept."""

from __future__ import annotations

import re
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
_RID = re.compile(r"\bRF[0-9a-fA-F]{8}\b")
_SECTION = re.compile(
    rf"(?m)(?:^|(?<=[\n;.,:])|(?<=and ))[ \t]*(?:[-*][ \t]+)?"
    rf"(?P<ids>{_RID.pattern}(?:(?:[ \t]+and[ \t]+|[ \t]+|[ \t]*,[ \t]*(?:\r?\n[ \t]*)?)"
    rf"{_RID.pattern})*)[ \t]*:"
)
_JOINS = re.compile(r"\band\s*\Z")
_WORD = re.compile(r"[^\W\d_]+")
#: Where one sentence of a note ends and the next begins.
_SENTENCE = re.compile(r"[ \t]*\n+[ \t]*|(?<=[.!?])[ \t]+(?=[A-Z])")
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
    draft: bool = False  #: a bug the lane only checked for duplicates: nothing was refused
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
            draft = r.outcome == RF.DRAFTED
            how = "Drafted and not filed:" if draft else r.outcome.capitalize()
            said = f"{how} `{r.command}`" + (f": {r.reason}" if r.reason else "")
            one = Refused(ident(r.command, r.reason), said, r.command, r.reason, True)
            one.draft = draft
            out.append(one)
    return out


@dataclass(frozen=True)
class _Record:
    """One record of the lane that may name a refusal."""

    kind: str
    id: str
    text: str

    def settles(self, r: Refused) -> str:
        """How it settles ``r``, "" when it does not."""
        if self.kind == "session.note":
            if r.id not in self.text or not _says(self.text):
                return ""  # a note of bare ids gives no reason
            if why := _reason(self.text, r.id):
                return f"the lane's reason: {why}"
            said = _mention(self.text, r.id)
            return f"the lane's reason: {said}" if _says(said) else "named in a note of the lane"
        own_words = self.kind != "task.added" and names(self.text, r)
        return f"{_FILED[self.kind]} {self.id}" if own_words or r.id in self.text else ""


def _records(events: Iterable[Any], inside: Inside) -> list[_Record]:
    """Bugs and tasks first, so that a note is only told when nothing was filed."""
    out = []
    for ev in events:
        filed = ev.kind in _FILED
        note = ev.kind == "session.note" and not (
            "final_report_run" in ev.data or str(ev.data.get("source") or "").startswith(FB.SOURCE)
        )
        if (filed or note) and inside(ev.ts, ev.agent):
            fields = ("title", "summary", "text", "body", "found_evidence")
            text = " ".join(str(ev.data.get(k) or "") for k in fields)
            out.append(_Record(ev.kind, ev.subject, text))
    return sorted(out, key=lambda r: r.kind == "session.note")


def settled(found: list[Refused], events: Iterable[Any], inside: Inside) -> list[Refused]:
    """``found`` with equal ones counted, each with what settles it."""
    one: dict[str, Refused] = {}
    for r in found:
        if r.id in one:
            one[r.id].times += 1
        else:
            one[r.id] = r
    records = _records(events, inside) if one else []
    for r in one.values():
        # a note with a section for it says more than one that only names it
        told = [x for x in records if x.kind != "session.note" or _reason(x.text, r.id)]
        r.settled = next((how for x in (*told, *records) if (how := x.settles(r))), "")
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


def _says(text: str) -> bool:
    """Whether ``text`` holds a word besides refusal ids: not "and"/"or", a bullet or a number."""
    return any(w.lower() not in ("and", "or") for w in _WORD.findall(_RID.sub(" ", text)))


def _mention(text: str, rid: str) -> str:
    """The sentences that name ``rid``, as written."""
    return " ".join(" ".join(s.split()) for s in _SENTENCE.split(text) if rid in s)


def _reason(text: str, rid: str) -> str:
    """Every section addressed to ``rid``, with its id intact; mentions are not sections."""
    marks = list(_SECTION.finditer(text))
    parts = []
    for i, own in enumerate(marks):
        heading = " ".join(own.group("ids").split())
        if rid not in _RID.findall(heading):
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        segment = " ".join(text[own.start("ids") : end].split())
        reason = segment[len(heading) :].strip(" ;:-,.")
        # "A: x and B: y": an "and" right before the next heading belongs to neither
        if i + 1 < len(marks) and _JOINS.search(text, 0, end):
            reason = reason.removesuffix(" and").rstrip(" ;:-,.")
        if reason:
            parts.append(f"{rid}: {reason}")
    return "; ".join(parts)
