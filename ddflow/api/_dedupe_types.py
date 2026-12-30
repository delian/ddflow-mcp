"""The value types and constants of the add-time duplicate check (see ``_dedupe``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core import outcome as O

#: What an add can be answered with. ``new``: not a duplicate, record it. The others point
#: at an existing record (``Answer.target``).
RELATIONS = ("new", "extends", "duplicate_of", "related")
#: Also accepted as an answer, never offered: append to the target instead of filing a
#: record (the old behaviour of ``extends``, now explicit -- B-extends-merges-into-open-target).
MERGE_INTO = "merge_into"
#: Kinds ``extends`` files a new record linked to instead of writing onto it: items whose
#: OWNER decides what is on them (task, phase, research), and decisions, which are never
#: edited in place (D-no-deletion; B-decision-extends-mutates-old-record). ``merge_into``
#: still appends to the rest; for a decision it is refused (see ``_point``).
LINK_ONLY_KINDS = ("task", "phase", "research", "decision")
#: Words listed to explain one match: enough to see why, few enough to read at a glance.
SHARED_WORDS = 5


def split_answer(spec: str) -> tuple[str, str]:
    """(relation, target) of an answer spec; ("", "") when empty. ``duplicate`` and ``dup``
    are ``duplicate_of``."""
    words = (spec or "").replace(":", " ").replace("=", " ").split()
    if not words:
        return "", ""
    rel = {"duplicate": "duplicate_of", "dup": "duplicate_of"}.get(words[0], words[0])
    return rel, " ".join(words[1:])


@dataclass(frozen=True)
class Answer:
    """What the adder says about a possible duplicate: ``new``, or ``extends`` /
    ``duplicate_of`` / ``related`` / ``merge_into`` plus the record it points at."""

    relation: str = ""
    target: str = ""
    #: A dry run: ``check_add`` writes nothing and returns the candidates (``--check``,
    #: ``check_only``). The add function returns it as it returns a refusal.
    check_only: bool = False

    @classmethod
    def parse(cls, spec: str) -> Answer:
        """``new``, ``extends X``, ``duplicate_of X`` (also ``duplicate X``), ``related X``,
        ``merge_into X``;
        a colon or equals sign may stand for the space. Empty is no answer. Anything else
        keeps its relation so ``problem`` can say what is wrong with it."""
        return cls(*split_answer(spec))

    def __bool__(self) -> bool:
        return bool(self.relation)

    @property
    def problem(self) -> str:
        if self.check_only and self.relation:
            return "a dry run (check) cannot also carry an answer: drop one of them"
        if not self.relation:
            return ""
        if self.relation not in (*RELATIONS, MERGE_INTO):
            return f"unknown answer {self.relation!r}: one of {', '.join((*RELATIONS, MERGE_INTO))}"
        if self.relation == "new" and self.target:
            return "'new' names no record"
        if self.relation != "new" and not self.target:
            return f"{self.relation!r} needs the id of the record it points at"
        return ""


@dataclass
class Checked:
    """The verdict on one add. At most one of ``refusal`` / ``extension`` is set."""

    refusal: O.Outcome | None = None
    #: The existing record the text was added to instead of making a new one:
    #: {target, kind, relation, text, score, auto}. Applied by ``extend``.
    extension: dict[str, Any] | None = None
    #: Merged into the add event's data: ``extends`` / ``duplicate_of`` / ``related`` and
    #: the ``dedupe`` answer.
    fields: dict[str, Any] = field(default_factory=dict)
    #: Candidates (id, kind, title, state, score, shared) the adder was shown.
    shown: list[dict[str, Any]] = field(default_factory=list)
    #: Set when the check could not run (an index that would not open); the add goes ahead.
    unavailable: str = ""
    #: Who is told, for a link onto a record somebody is working: {id, state, holder} --
    #: ``holder`` is the agent holding its lease, '' when nobody does (it is closed).
    notify: dict[str, str] = field(default_factory=dict)
    #: ``related`` also links the other way, after the add: [(subject, target)].
    back_links: list[tuple[str, str]] = field(default_factory=list)

    def data(self) -> dict[str, Any]:
        """What an add's result carries about the check, whatever the outcome."""
        out: dict[str, Any] = {}
        if self.shown:
            out["candidates"] = self.shown
        answer = self.fields.get("dedupe")
        if answer:
            out["dedupe"] = answer
        for relation in ("extends", "duplicate_of", "related"):
            if relation in self.fields:
                out[relation] = self.fields[relation]
        if self.notify:
            out["holder"] = self.notify
        if self.unavailable:
            out["dedupe_unavailable"] = self.unavailable
        return out


@dataclass(frozen=True)
class Record:
    """The record about to be added, as the check reads it. ``event_kind`` is the add's
    event, so a refusal renders like the add; ``rid`` the id it will be filed under;
    ``item`` what it is filed against (a bug's item, a task's parent); ``replaces`` the
    records of its kind that it supersedes."""

    kind: str
    event_kind: str
    rid: str
    title: str = ""
    body: str = ""
    item: str = ""
    replaces: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return "\n".join(x for x in (self.title, self.body) if x)
