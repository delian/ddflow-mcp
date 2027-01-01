"""An agent's open question to the operator: filed once, answered by a person, delivered once
(HYB-question-relay).

The question is an ask of type ``question`` on the one ask engine, so every surface that shows an
ask shows it, and only a person answers it (`ask.engine.answer`, the harness channel). This module
adds what a worker needs around that: filing with a dedupe key, who may read the answer, and the
single delivery. Question and answer text are DATA: one printable line here, fenced by the callers
that hand them to another agent."""

from __future__ import annotations

import copy
import importlib
import json
from dataclasses import dataclass
from typing import Any

from ...config import Config
from ...core import provenance as P
from ...core.handlers.asks import ANSWERED, APPROVED, PENDING, WITHDRAWN, asks_of, status
from ..ask import engine as E
from ..logview import log_view, view_state

AskRefused = E.AskRefused
QUESTION = E.QUESTION
#: What the structured question tools accept: the narrowest one takes two to four choices.
MIN_OPTIONS, MAX_OPTIONS = 2, 4
#: Words the engine itself records as outcomes: an option spelled so would read as a grant.
RESERVED = frozenset({APPROVED, E.DENIED, ANSWERED})


@dataclass(frozen=True)
class Filed:
    id: str
    #: False when the same question was already asked and is returned unchanged.
    new: bool
    state: str
    #: True when the answer was already handed over: it is read with `approvals show` now.
    delivered: bool = False


def flat(text: str) -> str:
    """One printable line: no control, format or line-break character reaches the person."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())


def record_of(row: dict[str, Any]) -> dict[str, Any]:
    """What was asked (item, text, options, key), from the row's canonical record."""
    try:
        got = json.loads(row.get("canon") or "{}")
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _check_advice(options: list[str], recommend: str, why: str) -> None:
    if recommend and options and recommend.casefold() not in {o.casefold() for o in options}:
        raise AskRefused(f"the recommended answer {recommend!r} is none of the options")
    if why and not recommend:
        raise AskRefused("`why` explains a recommended answer: give the recommended one too")


def _checked(
    cfg: Config, text: str, options: list[str], recommend: str = "", why: str = ""
) -> tuple[str, list[str]]:
    text, options = flat(text), [flat(o) for o in options]
    recommend, why = flat(recommend), flat(why)
    limit = cfg.lease.inbox_max_chars
    if not text:
        raise AskRefused("a question needs its text: what should the operator decide?")
    if sum(map(len, (text, recommend, why, *options))) > limit:
        raise AskRefused(
            f"the question is longer than {limit} characters ([lease].inbox_max_chars): ask the "
            "one decision, and keep the detail in the item or a note"
        )
    if options and not (
        MIN_OPTIONS <= len(options) <= MAX_OPTIONS
        and all(options)
        and len({o.casefold() for o in options}) == len(options)
    ):
        raise AskRefused(
            f"give {MIN_OPTIONS} to {MAX_OPTIONS} different options, or none for a free-text answer"
        )
    _check_advice(options, recommend, why)
    if bad := [o for o in options if o.casefold() in RESERVED]:
        raise AskRefused(f"{bad[0]!r} is ddflow's own word for an outcome: name the choice itself")
    return text, options


def _existing(rows, agent: str, want: dict[str, Any], cfg: Config, now: float) -> dict | None:
    """This agent's earlier ask of the same question, if it still stands. A key stands until its
    ask expires or is withdrawn; without one, an answer already delivered ends it. An answer
    that no longer proves to be a person's never stands: asking again must ask again."""
    for r in sorted(rows, key=lambda r: r["requested_at"], reverse=True):
        if r["type"] != QUESTION or r["requested_by"] != agent:
            continue
        rec, key = record_of(r), want["key"]
        if rec.get("key", "") != key or status(r, now) not in (PENDING, ANSWERED):
            continue
        if r["state"] == ANSWERED and unproven(r, cfg):
            continue
        if rec == want:
            if key or not r["used"]:
                return r
        elif key:
            back = (
                f", or take that one back with `ddflow approvals withdraw {r['id']}`"
                if status(r, now) == PENDING
                else f" (it is answered: `ddflow approvals show {r['id']}`)"
            )
            raise AskRefused(
                f"key {key!r} already names {r['id']}, another question: use another key{back}"
            )
    return None


def file(
    log,
    cfg: Config,
    *,
    agent: str,
    text: str,
    options: list[str] | tuple[str, ...] = (),
    item: str = "",
    key: str = "",
    recommend: str = "",
    why: str = "",
    now: float,
) -> Filed:
    """Ask the operator ``text`` (one of ``options``, or free text). Asking the same thing again
    returns the first ask, so a retry never asks twice."""
    text, opts = _checked(cfg, text, list(options), recommend, why)
    recommend, why = flat(recommend), flat(why)
    want = {"item": item, "key": flat(key), "options": opts, "text": text}
    if recommend:  # only non-empty advice is recorded
        want["recommend"] = recommend
        if why:
            want["why"] = why
    with log_view(), log.decide_then_append(lambda: asks_of(view_state(log))) as asks:
        at = now
        if row := _existing(asks.values(), agent, want, cfg, at):
            return Filed(row["id"], False, status(row, at), bool(row["used"]))
        waiting = sum(
            r["type"] == QUESTION and r["requested_by"] == agent and status(r, at) == PENDING
            for r in asks.values()
        )
        if waiting >= cfg.lease.inbox_max_pending:
            raise AskRefused(
                f"{waiting} of your questions already wait for the operator "
                "([lease].inbox_max_pending): wait for those or withdraw one"
            )
        canon = json.dumps(want, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        about = f" about {item}" if item else ""
        asked = E.request(
            log,
            cfg,
            subject=item or f"a question from {agent}",
            kind=QUESTION,
            text=f"Agent {agent} asks{about}: {text}",
            digest=E.digest_of(canon),
            canon=canon,
            options=opts,
            now=now,
        )
        return Filed(asked.id, True, PENDING)


#: Structured question tools demand choices and let the person type instead of choosing. These two
#: stand in for a free-text question's missing choices; picking one is not an answer.
NO_CHOICES = (
    ("(type the answer instead)", "choose the free-text field of this question and type it"),
    ("(leave this question open)", "answer later; the question stays open"),
)


def not_an_answer(row: dict[str, Any], answer: str) -> bool:
    return row["type"] == QUESTION and not row["options"] and answer in dict(NO_CHOICES)


#: What is said of an answer that is none of the options its question offers.
OWN_WORDS = "own words, no option chosen"
#: The one word that leaves a question open.
LATER = "later"


def own_words(row: dict[str, Any]) -> bool:
    """Whether the person answered a question with options in their own words: the outcome is then
    the engine's word and none of the options, so nobody takes the answer for one."""
    words = row["type"] == QUESTION and row["outcome"] == ANSWERED and bool(_plain(row["answer"]))
    return words and bool(row["options"]) and not option_of(row, row["answer"])


def _plain(text: str) -> str:
    return text.strip().casefold()


def option_of(row: dict[str, Any], answer: str) -> str:
    """The option that ``answer`` is, also when it was typed with other case or space; "" for none."""
    options = [str(o) for o in row.get("options") or ()]
    if answer in options:
        return answer
    same = [o for o in options if _plain(o) == _plain(answer)]
    return same[0] if len(same) == 1 else ""


def not_their_words(row: dict[str, Any], answer: str, offered: tuple[str, ...] | None) -> str:
    """Why ``answer``, which is none of the question's options, is not recorded as words of the
    person, or "". ``offered``: the labels of the dialog that an agent opened for it. A transcript
    does not tell a picked label from typed text, so what equals a label is a label; and words typed
    beside other choices than the recorded ones are about those."""
    qid, options = row["id"], [str(o) for o in row.get("options") or ()]
    again = f"{qid} stays open: show them what `ddflow approvals ask {qid}` prints, unaltered"
    if not _plain(answer):
        return f"the answer is empty; {again}"
    if offered is None:
        return f"the dialog for {qid} was no plain choice of one option; {again}"
    if _plain(answer) in map(_plain, offered):
        return f"{answer!r} is a label of the dialog that {qid} does not offer; {again}"
    shown = sorted(offered)
    if shown != sorted(options) and (options or shown != sorted(dict(NO_CHOICES))):
        offers = ", ".join(options) or "none, the person types the answer"
        return f"the dialog for {qid} had other options than it offers ({offers}); {again}"
    if _plain(answer).rstrip(".!") == LATER:
        return f"the person said {LATER!r}: {qid} stays open"
    return ""


def surfaced(row: dict[str, Any]) -> str:
    """The exact text put to the person. The transcript scanners filter on the ask id, and a
    stored question does not carry its own, so it is embedded here."""
    return f"{row['text']} [{row['id']}]"


def payload(row: dict[str, Any]) -> dict[str, Any]:
    """The structured question-tool input for a question: its choices, or the stand-ins."""
    rec = record_of(row)
    given = [
        (
            str(o),
            f"recommended by the asker: {rec.get('why') or 'no reason given'}"
            if rec.get("recommend", "").casefold() == str(o).casefold()
            else "answer the question with this option",
        )
        for o in row["options"]
    ]
    return {
        "questions": [
            {
                "question": surfaced(row),
                "header": "Question",
                "multiSelect": False,
                "options": [{"label": o, "description": d} for o, d in given or NO_CHOICES],
            }
        ]
    }


#: A harness marks the option it suggests by a label suffix (Claude's convention).
RECOMMENDED_MARK = "(recommended)"


def split_recommended(options: list[str]) -> tuple[list[str], str]:
    """``options`` without the "(Recommended)" mark, and the marked one ("" when none is)."""
    out, rec = [], ""
    for given in options:
        o = str(given)
        if o.rstrip().lower().endswith(RECOMMENDED_MARK):
            o = o.rstrip()[: -len(RECOMMENDED_MARK)].rstrip()
            rec = rec or o
        out.append(o)
    return out, rec


def advised(row: dict[str, Any]) -> list[dict[str, str]]:
    """Each recommendation on the ask as ``{by, role, recommend, why}``: a question's own record, or
    an approval's requester and relayer (services/approvals/advice)."""
    given = [(row.get("advice"), "requester"), (row.get("relay_advice"), "relayer")]
    if row.get("type") == QUESTION:
        given = [(record_of(row), "requester")]
    return [
        {
            "by": str(rec.get("by") or row["requested_by"]),
            "role": role,
            "recommend": str(rec["recommend"]),
            "why": str(rec.get("why") or ""),
        }
        for rec, role in given
        if rec and rec.get("recommend")
    ]


def recommendations(row: dict[str, Any]) -> list[tuple[str, str, str]]:
    """``(author, "relayer: " or "", "X, because Y")`` of each of `advised`: the text is the
    author's words, for a caller that fences it."""
    return [
        (
            r["by"],
            "relayer: " if r["role"] == "relayer" else "",
            r["recommend"] + (f", because {r['why']}" if r["why"] else ""),
        )
        for r in advised(row)
    ]


def recommendation(row: dict[str, Any]) -> str:
    """All of `advised` on one line, or "". Each names its author, and an author's own words are
    quoted, so no text can pass for a second recommendation (Ba6793e2b24)."""

    def said(r: dict[str, str]) -> str:
        who = f"relayer {r['by']}" if r["role"] == "relayer" else r["by"]
        # an approval's choice is one of two fixed words; a question's is the asker's text
        choice = _quoted(r["recommend"]) if row.get("type") == QUESTION else r["recommend"]
        return f"{who}: {choice}" + (f", because {_quoted(r['why'])}" if r["why"] else "")

    return "; ".join(map(said, advised(row)))


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def waiting_on(state, agent: str, item: str, now: float) -> list[str]:
    """Ids of ``agent``'s questions (about ``item``) that no person has answered yet."""
    at = now
    return [
        r["id"]
        for r in asks_of(state).values()
        if r["type"] == QUESTION
        and r["requested_by"] == agent
        and status(r, at) == PENDING
        and (not item or record_of(r).get("item") == item)
    ]


def may_read(row: dict[str, Any], agent: str, holds: bool) -> bool:
    """The asker, or whoever now holds the item the question is about (``holds``): a successor
    must not have to ask again."""
    return row["requested_by"] == agent or holds


def undelivered(row: dict[str, Any]) -> bool:
    return row["type"] == QUESTION and row["state"] == ANSWERED and not row["used"]


#: The channels whose module registers a proof check when it is imported, named as `via` records them.
PROVING_CHANNELS = ("harness", "signed")


def unproven(row: dict[str, Any], cfg: Config) -> str:
    """Why an answered row cannot be shown to be a person's answer, or "". An answer given at a
    terminal is taken at its word (level 1): no record of it exists to check, here or where it is
    spent, so this tells apart only what claims a channel that keeps a proof."""
    by_rule = row.get("policy") or row["via"] == "policy"  # a standing rule's row is no person's
    if by_rule or not row["human"] or row["source"] not in E.ANSWER_SOURCES:
        return f"the answer to {row['id']} is not recorded as a person's"
    if row["via"] in PROVING_CHANNELS and row["via"] not in E.LEVEL_VERIFIERS:
        # Deferred: importing the channel registers its check. The gates first: the channel
        # reaches them through `evidence`, and entered from there the two import in a circle.
        importlib.import_module("ddflow.services.gates")
        importlib.import_module(f"{__package__}.{row['via']}")
    check = E.LEVEL_VERIFIERS.get(
        row["via"]
    )  # a channel that can prove its answer must, at any level
    if (check is not None and not check(row, cfg)) or E.verified_level(row, cfg) < row["level"]:
        return (
            f"the answer to {row['id']} claims the {row['via']} channel, and its record there "
            "no longer proves it: ask again"
        )
    return ""


def why_not(row: dict[str, Any], agent: str, holds: bool, cfg: Config, now: float) -> str:
    """Why waiting on this question cannot end with an answer for ``agent``, or ""."""
    qid, state = row["id"], status(row, now)
    if not may_read(row, agent, holds):
        return (
            f"{qid} was asked by {row['requested_by']}: only that agent, or the holder of the "
            f"item it is about, is handed the answer (`ddflow approvals show {qid}` shows it)"
        )
    if state == PENDING:
        return ""
    if state != ANSWERED:
        word = "was withdrawn" if state == WITHDRAWN else "expired unanswered"
        return f"{qid} {word}: ask again if the decision is still needed"
    if row["used"]:
        by = row["consumed"][-1]["by"]
        return (
            f"the answer to {qid} was already handed to {by}: an answer is used once "
            f"(`ddflow approvals show {qid}` shows it)"
        )
    return unproven(row, cfg)


def answer_text(row: dict[str, Any]) -> str:
    """The chosen option, or the person's words (`own_words` tells which, where both can be)."""
    return row["answer"] or row["outcome"]


def fenced_answer(row: dict[str, Any]) -> str:
    """The question with its answer, as data for the agent that asked."""
    q = P.fence("question", row["id"], row["text"], P.Origin(P.AGENT, row["requested_by"]))
    a = P.fence("answer", row["id"], answer_text(row), P.Origin(P.OPERATOR, row["answered_by"]))
    return f"{q}\n{a}"


def deliver(log, ask_id: str, agent: str) -> dict[str, Any] | None:
    """Hand the answer over: record its single use and return the row, or None when another call
    took it first."""
    with log_view(), log.decide_then_append(lambda: asks_of(view_state(log)).get(ask_id)) as row:
        if row is None or not undelivered(row):
            return None
        log.append("ask.consumed", ask_id, {"id": ask_id, "by": agent, "digest": row["digest"]})
        return copy.deepcopy(row)  # an outer view moves its State; this is what was taken
