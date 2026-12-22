"""The recommendations agents attach to a request for approval (B5160f899f9): the requester's,
and that of the agent relaying it to the person (Q809a0a8665), kept and attributed apart.

Both are untrusted data beside the choices a person is offered and in `pending`/`show`. They are in
their own events, so they bind nothing: the digest, the labels and the question text the transcript is
matched against stay what the request was filed with. Only `approve` and `deny`
can be recommended, never the standing window, and ddflow never attaches one itself.

Ports and adapters: the only IO is the event log, reached through the reused log port
(`decide_then_append`, `append`) and the ask engine's reads over `logview`. `problem` and `line`
are pure domain rules; `attach` is the one application step."""

from __future__ import annotations

from typing import Any

from ...config import Config
from ..ask import engine as E
from ..logview import log_view, view_state
from .evidence import untrusted
from .question import flat

#: The only choices an agent may recommend.
CHOICES = ("approve", "deny")


def problem(cfg: Config, recommend: str, why: str) -> str:
    """Why this advice cannot be attached, or ""."""
    if why and not recommend:
        return "--why explains a recommendation: give --recommend approve|deny too"
    if recommend and recommend not in CHOICES:
        return (
            f"only {' or '.join(CHOICES)} can be recommended, not {recommend!r}: the standing "
            "window is the person's own choice"
        )
    limit = cfg.approvals.reason_chars
    if recommend and limit > 0 and len(flat(why)) > limit:
        return f"--why is longer than {limit} characters ([approvals].reason_chars)"
    return ""


def clipped(cfg: Config, why: str) -> str:
    """``why`` cut to what an advice may hold ([approvals].reason_chars; 0 holds none, as the
    request's reason is then not shown)."""
    return flat(why)[: max(cfg.approvals.reason_chars, 0)]


def attach(log, cfg: Config, ask_id: str, recommend: str, why: str) -> str:
    """Record the advice on a waiting approval request; why not, or "". The same advice again
    writes nothing."""
    with log_view(), log.decide_then_append(lambda: E.get(view_state(log), ask_id)) as row:
        if row is None:
            return f"no ask {ask_id}"
        if row["type"] == E.QUESTION:
            return f"{ask_id} is a question: its recommendation is given when it is filed"
        if E.status(row, None) != E.PENDING:
            return f"{ask_id} is {E.status(row, None)}: only a waiting request takes advice"
        want = {"recommend": recommend, "why": clipped(cfg, why), "by": log.agent_id}
        if row.get("advice" if row["requested_by"] == log.agent_id else "relay_advice") != want:
            log.append("ask.advised", ask_id, {"id": ask_id, **want})
    return ""


def line(advice: dict[str, Any], limit: int, role: str = "") -> str:
    """What the recommended choice's description says: who recommends it, and the quoted why."""
    why = advice.get("why", "")
    said = untrusted(why, limit) if why else "no reason given"
    who = role + flat(advice.get("by") or "the asker")
    return f"{who} recommends this (untrusted): {said}"


def describe(options: list[dict[str, str]], row: dict[str, Any], limit: int) -> None:
    """Add each recommendation to the description of the choice it names (approve, deny in
    order; the standing window is never one)."""
    for slot, role in (("advice", ""), ("relay_advice", "relayer ")):
        if advice := row.get(slot):
            chosen = options[CHOICES.index(advice["recommend"])]
            chosen["description"] += f". {line(advice, limit, role)}"
