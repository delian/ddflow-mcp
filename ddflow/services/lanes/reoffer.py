"""A headless lane that ends its turn asking for confirmation (B-kilo-lane-asks-confirmation-in-
headless-run). Nobody can answer a headless run, so the supervisor answers for the controller:
the lane's worktree mutations are pre-authorised, proceed. The re-invocation is the existing
``spawn resume`` route, bounded by ``[continuation].max_reoffers``. Pure: no agent names, no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from ...config import Config
from ...config_sections.agent import ASK_WAIT_MAX_S
from . import ended as EN


def answer(wait_s: int | None = None) -> str:
    """What a lane that asked is told. It names the sanctioned route for a real operator need.
    ``wait_s`` is ``agent.ask_wait_s`` (default: the config default), under every harness's shell
    limit; a value outside 1..ASK_WAIT_MAX_S is clamped into it."""
    wait = int(Config().agent.ask_wait_s if wait_s is None else wait_s)
    return _ANSWER.format(wait=min(max(wait, 1), ASK_WAIT_MAX_S))


_ANSWER = (
    "Proceed: this run is headless, nobody can answer, and every mutation in your own worktree "
    "for your claimed item (ddflow sync, commit, gates, merge, complete) is pre-authorised. "
    "Never end your turn to ask. Anything outside that (a push, another repo, a destructive "
    "act, a choice only a person can make) is not authorised: ask with ddflow approvals question "
    '"<the decision>" (--option A --option B for a choice), then ddflow wait --approval ID '
    "--timeout {wait} at most three times (a short wait fits every harness's shell limit); if still "
    "unanswered after that, park with the ddflow pause command the question printed and end: "
    "that is the one exception to never ending, and your answer will wake you. Continue the item now."
)
ANSWER = answer()

#: A model's last prose that hands the turn back to a user (a structural heuristic, not a knob).
#: STRONG forms are requests even when the sentence negates; WEAK forms state a need, so a
#: sentence that negates ("no longer need", "No additional confirmation is required") or merely
#: reports ("the tests confirm that") is not an ask.
_STRONG = re.compile(
    r"please\s+(?:confirm|approve|let me know|advise|clarify)"
    r"|\b(?:shall|should|may|can|could)\s+(?:i|we)\b[^.?!]*\?"
    r"|\b(?:do you|would you)\s+(?:want|like|wish)\b"
    r"|\b(?:before i proceed|awaiting (?:your )?(?:confirmation|approval))\b"
    r"|let me know (?:if|whether|how)",
    re.IGNORECASE,
)
_WEAK = re.compile(
    r"\bwait(?:ing)? (?:for|on) (?:your )?(?:confirmation|approval|permission)\b"
    r"|(?:^|[.;!]\s+|\byou )confirm (?:this|that|whether)\b"
    r"|\b(?:need|require)s?\s+(?:your\s+)?(?:confirmation|approval|permission|authori[sz]ation)\b"
    r"|\b(?:confirmation|approval|permission|authori[sz]ation)\s+(?:is\s+)?(?:required|needed)\b",
    re.IGNORECASE,
)
_NEGATED = re.compile(r"\b(?:no|not|never|without)\b|n't", re.IGNORECASE)
#: How far before a weak match a negator still negates it ("no longer need", "No further approval").
_NEG_REACH = 30
#: Where one clause ends and the next begins (a negator belongs to its own clause only).
_CLAUSE = re.compile(r"[,;:()\u2014\u2013]|\s-\s|\b(?:and|but|so|because|however)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.;!?])\s+|\n+")


#: How much of the closing prose is read: a past mention far above is not an ask.
_TAIL = 2000


def _weak_ask(sent: str) -> bool:
    """A weak form whose own few words before it (and its own words) carry no negator."""
    for m in _WEAK.finditer(sent):
        clause = _CLAUSE.split(sent[max(0, m.start() - _NEG_REACH) : m.end()])[-1]
        if not _NEGATED.search(clause):
            return True
    return False


def asks_confirmation(text: str) -> bool:
    tail = re.sub(r"[*_`]+", "", (text or "")).strip()[-_TAIL:]
    if re.search(r"\?\s*$", tail):
        return True
    return any(_STRONG.search(sent) or _weak_ask(sent) for sent in _SENTENCE.split(tail))


_EXCERPT = 300  #: longest ask quoted whole; a longer one keeps its head and its tail


def excerpt(text: str) -> str:
    """The ask for a registry detail: whole when short, else its first and last halves."""
    if len(text) <= _EXCERPT:
        return text
    half = _EXCERPT // 2
    return f"{text[:half]} ... {text[-half:]}"


def last_text(events: Iterable[Any]) -> str:
    """The lane's final prose: the newest settled text with no tool call after it ('' otherwise)."""
    text = ""
    for ev in events:
        kind = getattr(ev, "event", "")
        if kind == "settled":
            text = str((getattr(ev, "fields", None) or {}).get("text") or "")
        elif kind not in ("usage", "started"):
            text = ""
    return text


def should_reoffer(
    ended: Mapping[str, Any] | None, events: Iterable[Any], *, resumes: int, cap: int
) -> bool:
    """Unfinished, its last prose asks, and fewer than ``cap`` re-offers were made."""
    if (ended or {}).get("class") != EN.UNFINISHED or resumes >= cap:
        return False
    return asks_confirmation(last_text(events))
