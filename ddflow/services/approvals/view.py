"""What the open `approvals` commands (list, show, request, withdraw) need from the ask engine,
and nothing that answers. `api/` reaches the engine only through here, so that no agent-facing
module can record an answer (tests/test_ask_engine.py::test_no_mcp_or_api_module_can_record_an_answer);
the person-only verbs (approve, deny, revoke) live in `surfaces/commands/approvals.py`."""

from __future__ import annotations

import time
from collections.abc import Container
from typing import Any

from ...core import clock
from ...core.handlers.asks import asks_of
from ..actors import Actor
from ..ask import engine as E
from . import audit as AU

AskRefused = E.AskRefused


def status(row: dict[str, Any], now: float) -> str:
    return E.status(row, now)


def verified_level(row: dict[str, Any], cfg=None) -> int:
    return E.verified_level(row, cfg)


def answered_by_person(
    state, ask_id: str, *, max_age_s: float = 0.0, spent_on: frozenset[str] = frozenset(), now=None
) -> bool:
    """Is ``ask_id`` an ask a PERSON answered (terminal, credential or attested chat), and did
    not deny? The operator's word on a record rests on this and on nothing the recorder says
    about itself (B77e80b2991): a pending, withdrawn or expired ask, an answer a standing policy
    gave, a line appended without a recorded source, an approval already spent on a command, an
    ask in ``spent_on`` (already vouching for another record) and, when ``max_age_s`` is set,
    an answer older than that all fail: an old answer is not borrowed for new words."""
    row = asks_of(state).get(ask_id)
    if not (
        row
        and row["state"] == E.ANSWERED
        and row["outcome"] != E.DENIED
        and row["human"]
        and not row["policy"]
        and row["source"] in E.ANSWER_SOURCES
        # a question's one use is the hand-over to its asker, which vouches for nothing
        and (row["type"] == E.QUESTION or not row["used"])
        and ask_id not in spent_on
    ):
        return False
    if max_age_s > 0:
        at = clock.now_utc().timestamp() if now is None else now
        return at - clock.epoch(row["answered_at"], default=0.0) <= max_age_s
    return True


def withdraw(log, ask_id: str, *, actor: Actor, now: float | None = None) -> None:
    """The asker takes back a request still waiting (an approver may too)."""
    E.withdraw(log, ask_id, actor=actor, now=now)


def waiting_for_a_person(state, now: float | None = None) -> list[dict[str, Any]]:
    """The asks still waiting for a person to answer (oldest first): the command approvals AND
    the open questions (a question has an empty verb and is answered with free text,
    B-question-ask-unreachable)."""
    now = time.time() if now is None else now
    rows = [r for r in asks_of(state).values() if E.status(r, now) == "pending"]
    return sorted(rows, key=lambda r: r["requested_at"])


def answer_form(r: dict[str, Any]) -> str:
    """The command a person channel answers ``r`` with: by id for an approval; a question in chat
    (`ask` surfaces it, `attest` records the answer) or at the person's own terminal."""
    if r["type"] == E.QUESTION:
        return (
            f"ddflow approvals ask {r['id']} (then `ddflow approvals attest {r['id']}`), or a "
            f"person runs `ddflow approvals answer {r['id']} --text ANSWER`"
        )
    return f"ddflow approvals approve {r['id']} --digest DIGEST"


def _answer_form(r: dict[str, Any]) -> str:
    """The form a person answers ``r`` with: by id for an approval, in chat for a question."""
    if r["type"] == E.QUESTION:
        return f"{r['id']} (question from {r['requested_by']}, {answer_form(r)})"
    return (
        f"{r['id']} ({r['verb']} for {r['requested_by']}, digest {r['digest'][:12]}, "
        f"{answer_form(r)})"
    )


def pending_line(
    state,
    shown: int = 3,
    *,
    cfg=None,
    now: float | None = None,
    agent: str = "",
    leave: Container[str] = (),
) -> str:
    """One line for the brief and the status when a request waits for the operator, or "".
    ``leave``: askers whose requests are not this reader's to relay.

    Carries each request's DIGEST and answer form: the notice an MCP/chat surface renders for
    a remote operator says what to answer with, not only that an answer is wanted."""
    rows = [r for r in waiting_for_a_person(state) if r["requested_by"] not in leave]
    expiring = (
        AU.expiring_brief(state, cfg, now=now, agent=agent)
        if cfg is not None and now is not None
        else ""
    )
    if not rows:
        return expiring
    names = ", ".join(_answer_form(r) for r in rows[:shown])
    more = f" (+{len(rows) - shown} more)" if len(rows) > shown else ""
    have_req = any(r["type"] != E.QUESTION for r in rows)
    have_q = any(r["type"] == E.QUESTION for r in rows)
    noun = (
        "ask(s)" if have_req and have_q else ("approval request(s)" if have_req else "question(s)")
    )
    return (
        f"{len(rows)} {noun} wait for the operator: {names}{more}. "
        "`ddflow approvals pending` lists them with their digests; a person answers an "
        "approval with `ddflow approvals approve ID --digest DIGEST`, a question in chat (`ddflow approvals "
        "ask ID` surfaces it, `ddflow approvals attest ID` records the answer)." + expiring
    )


def expiring_brief(state, cfg, *, now: float, agent: str = "") -> str:
    """The compact lane-targeted near-expiry block reused by brief/status surfaces."""
    return AU.expiring_brief(state, cfg, now=now, agent=agent)
