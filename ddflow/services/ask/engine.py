"""One approvals-and-questions engine, local first (SE-ask-core, D-shared-engines-r2 1).

An ASK is a question put to a person, or an approval of something at a content digest. It is
requested, then answered, withdrawn or expired; every step is an event (`core/handlers/asks`),
so the inbox, the audit trail and a replay all read one record. This module holds no transport:
the CLI today, `ddflow serve` and the chat gateways later hand it an `Actor`
(`services/actors.resolve_actor`) and a string, and show the person whatever `request` returns.

The invariants, each pinned by `tests/test_ask_engine.py`:

* HUMAN-ONLY. `answer` records an outcome only for an actor whose role came from a terminal
  (a person at their own shell) or a credential (a paired token the caller verified; also an
  id it proved that `[agent].actors` names), and who
  holds capability ``approve`` -- or ``approve_marked`` for an ask the operator marked
  bot-answerable. An agent, and the whole MCP surface, resolves to the default role: it can
  ask (`request`) and read (`pending`, `verdict`), never answer. Marking an ask bot-answerable
  is itself an ``approve`` act, so an agent cannot route its own ask to a bot.
* DIGEST. An approval is of ``digest``: the answer must present the digest the person saw, and
  `verdict` approves only exactly that digest -- a later edit of the thing is not approved.
* ONE-TIME CODE. ``with_code`` mints a code, shown once and kept only as its hash; an answer
  from anything but a terminal (a remote channel proving the person got the message) must
  present it; a person at the terminal need not. The code is returned to the transport; before the answer the log holds only its hash, and
  the answer keeps the spent code so `verdict` can re-hash it.
* PROOF. The answer records its source and the one-time code it presented (spent by then); `verdict` re-checks
  both, so an `ask.answered` line appended by hand approves nothing. A terminal answer's source
  is the log's word (a same-uid process can write it): only the signed channel closes that.
* EXPIRY. An ask lapses at ``expires_at`` (``[agent].ask_ttl_s`` unless given); an answer after
  that is refused. The fold never reads a clock: `status` does.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...config import Config
from ...core import clock
from ...core.digest import content_digest
from ...core.handlers.asks import (
    ANSWERED,
    APPROVAL,
    APPROVED,
    EXPIRED,
    PENDING,
    QUESTION,
    asks_of,
    same_command_request,
    status,
)
from .. import controllers as CT
from ..actors import Actor, require
from ..approval import Verdict, token_hash
from ..logview import transaction_state, view_state

DENIED = "denied"
ANSWERED_WORD = ANSWERED  #: the outcome of a free-text answer; the text itself is `text`
#: Where an answer may come from: a person at a shell, a credential a caller proved, or an id a credential proved that
#: `[agent].actors` names (a gateway).
ANSWER_SOURCES = ("terminal", "credential", "named")
CAP_APPROVE = "approve"
CAP_APPROVE_MARKED = "approve_marked"


class AskRefused(ValueError):
    """The engine will not do that; the message says why and what to do instead."""


@dataclass(frozen=True)
class Command:
    """What makes an approval ask a GATED COMMAND's (services/approvals): the verb, its tier and
    minimum assurance level, how many times it may be spent, how long after the answer, and the
    canonical record the digest is of."""

    verb: str
    tier: str
    min_level: int
    uses: int = 1
    use_ttl_s: int = 0
    canon: str = ""
    #: The requester's whole untrusted reason, kept beside (never inside) the canonical digest.
    agent_reason: str = ""


@dataclass(frozen=True)
class Requested:
    id: str
    #: The one-time code, "" unless asked for. Shown to the person by the transport; the log
    #: keeps only its hash.
    code: str = ""


def _now(now: float | None) -> float:
    return clock.now_utc().timestamp() if now is None else now


def digest_of(content: str | bytes) -> str:
    """The content digest an approval is of (sha256, hex)."""
    return content_digest(content)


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


def denial(state: Any, subject: str) -> dict[str, Any] | None:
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


def _state(log):
    """The log's state now; inside `transaction_state` only what was appended is read."""
    return view_state(log)


def _check_request(kind, subject, text, digest, content, bot_answerable, actor) -> str:
    """Refuse an ask that could never be answered or is malformed; return the digest to use."""
    if kind not in (APPROVAL, QUESTION):
        raise AskRefused(f"an ask is an '{APPROVAL}' or a '{QUESTION}', not '{kind}'")
    if not subject:
        raise AskRefused("an ask needs a subject: what is being asked about")
    if kind == APPROVAL:
        digest = digest or (digest_of(content) if content else "")
        if not digest:
            raise AskRefused("an approval is of something: give its digest or its content")
    elif not text:
        raise AskRefused("a question needs its text")
    if not isinstance(bot_answerable, bool):
        raise AskRefused("bot_answerable is true or false, not " + repr(bot_answerable))
    if bot_answerable:
        why = require(actor, CAP_APPROVE) if actor is not None else "no actor named"
        if why:
            raise AskRefused(f"only an approver may mark an ask bot-answerable: {why}")
    return digest


def _command_fields(command: Command, kind: str) -> dict[str, Any]:
    if kind != APPROVAL or command.uses < 1 or command.min_level < 1 or command.use_ttl_s < 0:
        raise AskRefused("a command ask is an approval spent 1+ times at level 1+, usable 0+ s")
    fields = {
        "verb": command.verb,
        "tier": command.tier,
        "min_level": command.min_level,
        "uses": command.uses,
        "use_ttl_s": command.use_ttl_s,
        "canon": command.canon,
    }
    if command.agent_reason:
        fields["agent_reason"] = command.agent_reason
    return fields


def request(  # noqa: PLR0913 -- one keyword per facet of an ask; all keyword-only
    log,
    cfg: Config,
    *,
    subject: str,
    kind: str = APPROVAL,
    text: str = "",
    digest: str = "",
    content: str | bytes = "",
    options: tuple[str, ...] | list[str] = (),
    ttl_s: float | None = None,
    bot_answerable: bool = False,
    with_code: bool = False,
    actor: Actor | None = None,
    now: float | None = None,
    command: Command | None = None,
    ask_id: str = "",
    canon: str = "",
) -> Requested:
    """Put an ask. Anyone may ask; ``bot_answerable`` needs ``actor`` to hold ``approve``.
    ``canon`` is a question's own canonical record (an approval's comes with ``command``)."""
    digest = _check_request(kind, subject, text, digest, content, bot_answerable, actor)
    ttl = cfg.agent.ask_ttl_s if ttl_s is None else ttl_s
    if ttl <= 0:
        raise AskRefused("an ask must expire: ttl_s is above 0 (`agent.ask_ttl_s`)")
    ask_id = ask_id or new_ask_id()
    code = _mint_code(cfg.agent.ask_code_length) if with_code else ""
    data: dict[str, Any] = {
        "id": ask_id,
        "type": kind,
        "subject": subject,
        "text": text,
        "digest": digest,
        "options": list(options),
        "expires_at": clock.iso_at(_now(now) + ttl),
        "bot_answerable": bool(bot_answerable),
    }
    if code:
        data["code_hash"] = token_hash(code)
    if canon:
        data["canon"] = canon
    if command is not None:
        data.update(_command_fields(command, kind))
    if announce := CT.ANNOUNCE.get():  # who asks is on record before the ask is
        announce()
    log.append("ask.requested", ask_id, data)
    return Requested(ask_id, code)


def new_ask_id() -> str:
    """A fresh ask id, for a caller that must put it in the text the person reads (a channel that
    finds the answer by that text)."""
    return "Q" + secrets.token_hex(5)


def _mint_code(length: int) -> str:
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # no 0/O/1/I: read aloud or typed on a phone
    return "".join(secrets.choice(alphabet) for _ in range(max(4, length)))


def get(state, ask_id: str) -> dict[str, Any] | None:
    return asks_of(state).get(ask_id)


def pending(state, now: float | None = None) -> list[dict[str, Any]]:
    """The asks still waiting for a person, oldest first (the inbox)."""
    rows = [r for r in asks_of(state).values() if status(r, now) == PENDING]
    return sorted(rows, key=lambda r: r["requested_at"])


def _record_answer(log, cfg: Config, state, row, data: dict[str, Any], *, now: float) -> None:
    """Close existing sibling requests in the same event as the winning answer."""
    if row["verb"] and data["outcome"] == APPROVED:
        sibling_ids = [
            sibling["id"]
            for sibling in asks_of(state).values()
            if sibling is not row
            and status(sibling, now) == PENDING
            and same_command_request(sibling, row)
        ]
        if sibling_ids and _covers_min_level({**row, **data}, cfg):
            data["supersedes"] = sibling_ids
    log.append("ask.answered", row["id"], data)


def answer(  # noqa: PLR0913 -- one keyword per facet of an answer; all keyword-only
    log,
    cfg: Config,
    ask_id: str,
    outcome: str,
    *,
    actor: Actor,
    digest: str = "",
    code: str = "",
    text: str = "",
    via: str = "cli",
    level: int = 0,
    proof: str = "",
    now: float | None = None,
    window: bool = False,
) -> dict[str, Any]:
    """Record a person's answer. Raises `AskRefused` unless every invariant holds. Returns the
    folded row. ``outcome`` is approved/denied for an approval, one of the options for a
    question that has them, else 'answered' with the free text in ``text`` (also for one with options, where the channel proves the person's own words); ``digest`` is what
    the person saw."""
    if actor.source not in ANSWER_SOURCES:
        raise AskRefused(
            f"refusing: answering is a person's act, and {actor.id} acts as an agent "
            f"({actor.source}). An agent can ask and read; the operator answers from their own "
            "terminal or in chat (`ddflow approvals ask ID`, then `ddflow approvals attest ID`)."
        )
    with transaction_state(log):  # checked under the log's lock: two answers must not both land
        state = _state(log)
        row = get(state, ask_id)
        if row is None:
            raise AskRefused(f"no ask {ask_id}")
        now = _now(now)
        proven = bool(proof) and via in PROVES_WORDS
        _check_answerable(row, actor, outcome, digest, code, text, now, proven)
        human = actor.source == "terminal" or actor.can(CAP_APPROVE)
        _record_answer(
            log,
            cfg,
            state,
            row,
            {
                "id": ask_id,
                "outcome": outcome,
                "answer": text,
                "digest": digest,
                "by": actor.id,
                "role": actor.role,
                "via": via,
                "human": human,
                "coded": bool(code),
                "source": actor.source,
                "level": level if level >= 1 else 1,
                "code_presented": code,  # spent now: kept so `verdict` can re-hash it
                "proof": proof,  # a channel's own evidence (a harness tool_use id), see its verifier
                "opened_window": window,  # the standing-window choice re-opens the standing window
            },
            now=now,
        )
        return dict(get(_state(log), ask_id) or {})


def _check_question(row, outcome: str, text: str, proven: bool) -> None:
    """``proven``: the channel keeps a proof of the person's own words, which may then answer a
    question with options too, as what they are (outcome `ANSWERED_WORD`), never as an option."""
    words = outcome == ANSWERED_WORD and bool(text.strip())
    if row["options"]:
        own_words = proven and words and text not in row["options"]
        if outcome not in row["options"] and not own_words:
            raise AskRefused(f"{row['id']} is answered with one of: {', '.join(row['options'])}")
    elif not words:
        # free text goes in `text` (redacted in the log), never in the compared `outcome`
        raise AskRefused(f"{row['id']} takes free text: outcome '{ANSWERED_WORD}' and the text")


def _check_answerable(row, actor, outcome, digest, code, text, now, proven) -> None:
    ask_id = row["id"]
    state = status(row, now)
    if state == EXPIRED:
        raise AskRefused(f"{ask_id} expired at {row['expires_at']}; ask again")
    if state != PENDING:
        raise AskRefused(f"{ask_id} is already {state}")
    if not actor.can(CAP_APPROVE) and not (row["bot_answerable"] and actor.can(CAP_APPROVE_MARKED)):
        raise AskRefused(
            require(actor, CAP_APPROVE_MARKED if row["bot_answerable"] else CAP_APPROVE)
        )
    if row["type"] == APPROVAL:
        if outcome not in (APPROVED, DENIED):
            raise AskRefused(f"an approval is answered '{APPROVED}' or '{DENIED}'")
        if digest != row["digest"]:
            raise AskRefused(
                f"{ask_id} is of digest {row['digest']}, not {digest or 'none given'}: "
                "look at what is being approved and present its digest"
            )
    else:
        _check_question(row, outcome, text, proven)
    if row["code_hash"] and actor.source != "terminal":
        if not code or not hmac.compare_digest(token_hash(code), row["code_hash"]):
            raise AskRefused(f"{ask_id} needs the one-time code it was sent with")


def withdraw(log, ask_id: str, *, actor: Actor, now: float | None = None) -> None:
    """The asker (or an approver) takes a still-open ask back. Recorded as the actor."""
    with transaction_state(log):
        row = get(_state(log), ask_id)
        if row is None or status(row, now) != PENDING:
            raise AskRefused(f"{ask_id} is not pending")
        if actor.id != row["requested_by"] and not actor.can(CAP_APPROVE):
            raise AskRefused(f"only {row['requested_by']} or an approver may withdraw {ask_id}")
        log.append("ask.withdrawn", ask_id, {"id": ask_id, "by": actor.id})


def revoke(log, ask_id: str, *, actor: Actor) -> None:
    """An approver takes back an ANSWERED approval that still has uses left (RA-cli). A person's
    act, refused to any other identity before the ask is even looked up: the spend check
    (`consume`) refuses a revoked ask, and a use already spent stays spent."""
    why = require(actor, CAP_APPROVE)
    if actor.source not in ANSWER_SOURCES or why:
        raise AskRefused(why or f"revoking is a person's act, and {actor.id} acts as an agent")
    with transaction_state(log):
        row = get(_state(log), ask_id)
        if row is None or row["state"] != ANSWERED or row["outcome"] != APPROVED:
            raise AskRefused(f"{ask_id} is not an approved approval: nothing to revoke")
        if row["uses"] and row["used"] >= row["uses"]:
            raise AskRefused(f"{ask_id} is already spent: there is nothing left to revoke")
        log.append("ask.withdrawn", ask_id, {"id": ask_id, "by": actor.id, "revoked": True})


def record_policy(
    log,
    cfg: Config,
    *,
    subject: str,
    digest: str,
    text: str,
    command: Command,
    rule_id: str,
    agent: str,
    notify: int = 0,
    consume: bool = True,
) -> str:
    """A standing rule approved this command (RA-policy): the request, its answer by
    ``policy:<rule>`` (not a person: ``human`` false, ``policy`` true) and its single spend, in one
    transaction. Returns the ask id. Never reachable through `answer`: policy is no answer source.
    ``notify`` nonzero marks an operator notification on the answer (the retry-threshold rule:
    `approvals log` and `doctor` surface it). ``consume`` False records the answer WITHOUT its
    spend: a rule whose effect lands later records the spend with [`consume_policy`] once it has
    (the pins rule, Bebbcb8261c)."""
    with transaction_state(log):
        if said := denial(_state(log), subject):  # the one writer of a rule's answer
            raise AskRefused(f"the person denied this act ({said['id']}): no rule answers it")
        asked = request(log, cfg, subject=subject, digest=digest, text=text, command=command)
        answered = {
            "id": asked.id,
            "outcome": APPROVED,
            "digest": digest,
            "by": f"policy:{rule_id}",
            "role": "policy",
            "via": "policy",
            "human": False,
            "coded": False,
            "source": "policy",
            "level": 1,
            "policy": True,
        }
        if notify:
            answered["notify"] = notify
        state = _state(log)
        row = asks_of(state)[asked.id]
        _record_answer(log, cfg, state, row, answered, now=_now(None))
        if consume:
            log.append(
                "ask.consumed",
                asked.id,
                {"id": asked.id, "by": agent, "verb": command.verb, "digest": digest},
            )
    return asked.id


def consume_policy(
    log,
    ask_id: str,
    *,
    agent: str,
    verb: str,
    digest: str,
) -> None:
    """Spend a standing-rule answer that was recorded WITHOUT one ([`record_policy`]
    ``consume=False``): the effect the rule pre-approved has now landed, so the spend is recorded
    here instead of at answer time (Bebbcb8261c)."""
    with log.transaction():
        log.append(
            "ask.consumed",
            ask_id,
            {"id": ask_id, "by": agent, "verb": verb, "digest": digest},
        )


def sweep(log, now: float | None = None) -> list[str]:
    """Write the audit mark for every pending ask whose time has run out; return their ids."""
    done: list[str] = []
    with transaction_state(log):
        for row in list(asks_of(_state(log)).values()):
            if status(row, now) == EXPIRED and row["state"] == PENDING:
                log.append("ask.expired", row["id"], {"id": row["id"], "by": "sweep"})
                done.append(row["id"])
    return done


def verdict(state, subject: str, digest: str, now: float | None = None) -> Verdict:
    """Is ``subject`` approved as it is NOW (``digest``)? The consumer's one question: the
    latest answered approval of that subject must be 'approved', of exactly this digest, given
    by a person (or by a bot on an ask marked bot-answerable)."""
    rows = [r for r in asks_of(state).values() if r["subject"] == subject and r["type"] == APPROVAL]
    rows.sort(key=lambda r: r["requested_at"])
    answered = [r for r in rows if r["state"] == ANSWERED]
    if not answered:
        waiting = any(status(r, now) == PENDING for r in rows)
        return Verdict(
            False, f"{subject} is " + ("waiting for an answer" if waiting else "not approved")
        )
    return judge(answered[-1], digest)


#: Channel word (`via`) -> a function that re-verifies, from the answered row alone, that the
#: channel's proof holds (a transcript row, a signature, a code). A level above 1 is believed only
#: when its channel registered one and it says yes: an answer line written by hand claims any
#: level it likes.
LEVEL_VERIFIERS: dict[str, Callable[[dict[str, Any], Config], bool]] = {}
#: The channels whose verifier also proves the words of a person who chose none of the options.
PROVES_WORDS: set[str] = set()
#: An existing channel-specific assurance exception, consulted only for sibling status.
ASSURANCE_EXCEPTIONS: dict[str, Callable[[dict[str, Any], Config, int], bool]] = {}


def verified_level(row: dict[str, Any], cfg: Config | None = None) -> int:
    """The assurance level of an answered row that can be shown to hold: 1 (a terminal's word)
    unless the row's channel registered a verifier that confirms the higher level it claims."""
    claimed = row.get("level", 0)
    check = LEVEL_VERIFIERS.get(row.get("via", ""))
    believed = claimed > 1 and check is not None and check(row, cfg or Config())
    return claimed if believed else 1  # an answered row is at least a terminal's word


def _covers_min_level(row: dict[str, Any], cfg: Config) -> bool:
    if row["min_level"] <= 1:
        return True
    level = verified_level(row, cfg)
    exception = ASSURANCE_EXCEPTIONS.get(row["via"])
    return level >= row["min_level"] or (exception is not None and exception(row, cfg, level))


def judge(last: dict[str, Any], digest: str) -> Verdict:
    """Is this ANSWERED approval row an approval of ``digest`` by a person? The proof is
    re-checked here, not trusted from the row's own flags (B-ask-verdict-trusts-hand-appended-answer):
    a recorded source, the one-time code when the ask had one."""
    subject = last["subject"]
    if last["state"] != ANSWERED:
        return Verdict(False, f"{subject} is not answered", last)
    if last["outcome"] != APPROVED:
        return Verdict(False, f"{subject} was denied by {last['answered_by']}", last)
    if not (last["human"] or last["bot_answerable"]):
        return Verdict(False, f"{subject}: the answer was not a person's", last)
    # `human` and `coded` are the answer's own claims; the source and the proof of the code are
    # what `answer()` could check, so a line appended by hand without them approves nothing.
    if last["source"] not in ANSWER_SOURCES:
        return Verdict(False, f"{subject}: the answer carries no recorded source", last)
    if (
        last["code_hash"]
        and last["source"] != "terminal"
        and not hmac.compare_digest(token_hash(last["code_presented"]), last["code_hash"])
    ):
        return Verdict(False, f"{subject}: the answer did not present the one-time code", last)
    if last["digest"] != digest or last["answered_digest"] != digest:
        return Verdict(
            False,
            f"{subject} changed since it was approved (approved {last['answered_digest']}, "
            f"now {digest})",
            last,
        )
    return Verdict(True, f"{subject} approved by {last['answered_by']}", last)
