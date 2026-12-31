"""The fold of the ask events: what the approvals-and-questions engine asked and was answered.

`ask.requested` opens an ask (a question or an approval of ``digest``), `ask.answered` closes
it with an outcome a PERSON gave, `ask.withdrawn` is the asker taking it back and `ask.consumed` is a spent use of an answered approval (a gated command an agent then ran), `ask.returned` gives such a use back (what it was for never happened), and `ask.expired`
is the audit mark a sweep writes for an ask whose time ran out. The fold is pure: whether a
pending ask has EXPIRED is a question of ``expires_at`` against a clock, so it is answered by
`status` below (the engine re-exports it), never by the fold -- replaying a log at any time yields the same
rows. The engine in `services/ask` writes the request-and-answer events and nothing else does;
`ask.advised`, which binds and answers nothing, is written by `services/approvals/advice`.
"""

from __future__ import annotations

from typing import Any

from .. import clock
from ..events import Event
from ..records import State

APPROVAL = "approval"  #: the ask type whose answer a gated command spends
QUESTION = "question"  #: the ask type whose answer is handed back to the asker
APPROVED = "approved"  #: the outcome that grants it
PENDING = "pending"
ANSWERED = "answered"
WITHDRAWN = "withdrawn"
EXPIRED = "expired"
SUPERSEDED = "superseded"

_SCOPE_FIELDS = (
    "verb",
    "subject",
    "digest",
    "tier",
    "uses",
    "use_ttl_s",
    "bot_answerable",
)


def same_command_request(candidate: dict[str, Any], winner: dict[str, Any]) -> bool:
    """Whether the winning request covers a pending request's scope and assurance.

    A command digest binds the action. Equivalent requests can come from different agents.
    A request requiring a one-time challenge needs a winner that required one as well.
    """
    return (
        candidate["type"] == winner["type"] == APPROVAL
        and bool(winner["verb"])
        and all(candidate[field] == winner[field] for field in _SCOPE_FIELDS)
        and (not candidate["code_hash"] or bool(winner["code_hash"]))
        and candidate["min_level"] <= winner["min_level"]
    )


def status(row: dict[str, Any], now: float | None = None) -> str:
    """Return the ask's state. A pending ask past ``expires_at`` is expired.
    Read-only: it records nothing, so a reader (a wait loop, a view) may import it without
    importing the engine that writes answers."""
    if row["state"] != PENDING:
        return row["state"]
    at = clock.now_utc().timestamp() if now is None else now
    return EXPIRED if clock.epoch(row["expires_at"], default=0.0) <= at else PENDING


def asks_of(st: State) -> dict[str, dict[str, Any]]:
    """The folded asks, ask id -> row. A declared `State` field since SE-state-asks-field
    (before, it was setdefault'd beside the declared fields); every reader goes through
    here, so the fold stays in one place. The setdefault stays: a declared-field instance
    returns its field dict, and one built WITHOUT ``__init__`` (a pre-field pickle) gets
    the dict lazily, exactly the old one-op create."""
    return st.__dict__.setdefault("asks", getattr(st, "asks", {}))


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _id(ev: Event) -> str:
    return str(ev.data.get("id") or ev.subject)


def h_requested(st: State, ev: Event) -> None:
    d = ev.data
    ask_id = _id(ev)
    if not ask_id or ask_id in asks_of(st):
        return  # the first request owns the id; a replayed duplicate changes nothing
    asks_of(st)[ask_id] = {
        "id": ask_id,
        "type": str(d.get("type", "approval")),
        "subject": str(d.get("subject", "")),
        "text": str(d.get("text", "")),
        "digest": str(d.get("digest", "")),
        "options": list(d.get("options") or []),
        "expires_at": str(d.get("expires_at", "")),
        "code_hash": str(d.get("code_hash", "")),
        "verb": str(d.get("verb", "")),
        "tier": str(d.get("tier", "")),
        "min_level": _int(d.get("min_level")),
        # an approval is spent once; a question's answer is handed to its asker once
        "uses": _int(d.get("uses")) or (1 if d.get("verb") or d.get("type") == QUESTION else 0),
        "use_ttl_s": _int(d.get("use_ttl_s")),
        "canon": str(d.get("canon", "")),
        **({"agent_reason": str(d["agent_reason"])} if d.get("agent_reason") else {}),
        "used": 0,
        "consumed": [],
        "bot_answerable": d.get("bot_answerable") is True,
        "requested_by": ev.agent,
        "requested_at": ev.ts,
        "state": PENDING,
        "outcome": "",
        "answer": "",
        "answered_by": "",
        "answered_digest": "",
        "coded": False,
        "source": "",
        "level": 0,
        "proof": "",
        "policy": False,
        "opened_window": False,
        "code_presented": "",
        "role": "",
        "via": "",
        "human": False,
        "notify": 0,
        "answered_at": "",
    }


def _act(subject: str) -> tuple[str, str, set[str]] | None:
    """(verb, item, targets) of a command ask's subject `cmd:<verb>:<item>:<target>`
    (`canon.Canon.subject`); a list of gates is each of them."""
    kind, _, rest = subject.partition(":")
    verb, _, rest = rest.partition(":")
    item, sep, target = rest.partition(":")
    if kind != "cmd" or not sep:
        return None
    # undo `Canon.subject`'s two escapes (no url parser: the core imports no network module)
    verb, item, target = (p.replace("%3A", ":").replace("%25", "%") for p in (verb, item, target))
    return verb, item, set(target.split(","))


def denial(state: State, subject: str) -> dict[str, Any] | None:
    """The request by which a person's latest word on the act ``subject`` names is no: denied, or
    an approval revoked. None when they never said, or approved it since. The act is the verb,
    item and target, whatever state of the tree or arguments the request was of; where the target
    lists gates, a no to any one of them holds. No standing rule answers such an act
    (B-retry-rule-approves-after-operator-denied)."""
    want = _act(subject)
    if want is None:
        return None
    latest: dict[str, tuple[str, bool, dict[str, Any]]] = {}
    for row in asks_of(state).values():
        if row.get("revoked_by"):
            at, no = row.get("revoked_at", ""), True
        elif row["state"] == ANSWERED and row["human"]:
            at, no = row["answered_at"], row["outcome"] != APPROVED
        else:
            continue
        act = _act(row["subject"])
        if act is None or act[:2] != want[:2]:
            continue
        for target in act[2] & want[2]:
            if target not in latest or at >= latest[target][0]:
                latest[target] = (at, no, row)
    said_no = [(at, row) for at, no, row in latest.values() if no]
    return max(said_no, key=lambda said: said[0])[1] if said_no else None


def h_answered(st: State, ev: Event) -> None:
    rows = asks_of(st)
    row = rows.get(_id(ev))
    if row is None or row["state"] != PENDING:
        return  # an answer to nothing, or a second answer: the first one stands
    d = ev.data
    row.update(
        state=ANSWERED,
        outcome=str(d.get("outcome", "")),
        answer=str(d.get("answer", "")),
        answered_by=str(d.get("by", "")),
        answered_digest=str(d.get("digest", "")),
        coded=d.get("coded") is True,
        source=str(d.get("source", "")),
        level=_int(d.get("level")),
        proof=str(d.get("proof", "")),
        policy=d.get("policy") is True,
        code_presented=str(d.get("code_presented", "")),
        role=str(d.get("role", "")),
        via=str(d.get("via", "")),
        human=d.get("human") is True,
        notify=_int(d.get("notify")),
        opened_window=d.get("opened_window") is True,
        answered_at=ev.ts,
    )
    supersedes = d.get("supersedes")
    if (
        row["outcome"] != APPROVED
        or row["answered_digest"] != row["digest"]
        or not isinstance(supersedes, list)
    ):
        return
    answered_at = clock.epoch(ev.ts, default=0.0)
    for ask_id in supersedes:
        sibling = rows.get(ask_id) if isinstance(ask_id, str) else None
        if (
            sibling
            and status(sibling, answered_at) == PENDING
            and same_command_request(sibling, row)
        ):
            sibling.update(state=SUPERSEDED, superseded_by=row["id"])


def h_advised(st: State, ev: Event) -> None:
    """What an agent recommends for a waiting approval: untrusted words beside the choices, never
    part of what is bound or answered (services/approvals/advice). The requester's and a
    relayer's are kept apart, so neither replaces the other; the latest relayer's stands."""
    row = asks_of(st).get(_id(ev))
    if row is None or row["state"] != PENDING or row["type"] == QUESTION:
        return  # an answered request keeps what the person was shown
    d = ev.data
    if d.get("recommend") not in ("approve", "deny"):
        return  # a hand-edited or foreign event: there is no such choice to describe
    by = str(d.get("by", ""))
    row["advice" if by == row["requested_by"] else "relay_advice"] = {
        "recommend": str(d["recommend"]),
        "why": str(d.get("why", "")),
        "by": by,
    }


def h_consumed(st: State, ev: Event) -> None:
    """A use of an answered approval was spent by ``by``. Uses beyond the ask's own are not
    counted (a replayed duplicate changes nothing past the cap)."""
    row = asks_of(st).get(_id(ev))
    if row is None or row["state"] != ANSWERED or row["uses"] <= 0 or row["used"] >= row["uses"]:
        return
    row["used"] += 1
    row["consumed"].append(
        {
            "by": str(ev.data.get("by", "")),
            "effect": str(ev.data.get("effect", "")),
            "verb": str(ev.data.get("verb", "")),
            "digest": str(ev.data.get("digest", "")),
            "grade": str(ev.data.get("grade", "")),
            "at": ev.ts,
            "use": ev.id,
        }
    )


def h_returned(st: State, ev: Event) -> None:
    """A use of an approval was for something that never happened: it counts as unused. ``use`` names
    it (the id of its `ask.consumed`), and only the agent that spent it gives it back: a replayed or
    late event changes no other use."""
    row = asks_of(st).get(_id(ev))
    if row is None or row["state"] != ANSWERED or not ev.data.get("use"):
        return
    kept = [c for c in row["consumed"] if (c["use"], c["by"]) != (ev.data["use"], ev.agent)]
    row["used"] -= len(row["consumed"]) - len(kept)
    row["consumed"] = kept


def _closer(state: str):
    def handler(st: State, ev: Event) -> None:
        row = asks_of(st).get(_id(ev))
        if row is not None and row["state"] == PENDING:
            row.update(state=state, answered_at=ev.ts, answered_by=str(ev.data.get("by", "")))

    return handler


def h_withdrawn(st: State, ev: Event) -> None:
    """The asker took a pending ask back -- or a person REVOKED an answered approval
    (``revoked``): its outcome stays on the row, its state no longer lets anyone spend it."""
    row = asks_of(st).get(_id(ev))
    if row is not None and row["state"] == ANSWERED and ev.data.get("revoked") is True:
        row.update(state=WITHDRAWN, revoked_by=str(ev.data.get("by", "")), revoked_at=ev.ts)
        return
    winner = ev.data.get("superseded_by")
    if row is not None and row["state"] == PENDING and isinstance(winner, str) and winner:
        # a tidy found an identical approved command: the asker is pointed at it, as an answer's
        # own sibling close would (state `superseded`, `superseded_by` the winner)
        row.update(
            state=SUPERSEDED,
            superseded_by=winner,
            answered_at=ev.ts,
            answered_by=str(ev.data.get("by", "")),
        )
        return
    _closer(WITHDRAWN)(st, ev)


ASK_HANDLERS = {
    "ask.requested": h_requested,
    "ask.answered": h_answered,
    "ask.advised": h_advised,
    "ask.consumed": h_consumed,
    "ask.returned": h_returned,
    "ask.withdrawn": h_withdrawn,
    "ask.expired": _closer(EXPIRED),
}
