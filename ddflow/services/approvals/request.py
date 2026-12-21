"""File an operator-approval request for a gated command (RA-request, D-RA-1/2/Q12).

The refusal site (or the agent) calls `file`: an ask on the one ask engine whose digest is the
canonical command's, whose text is rendered HERE from that record (never written by the agent),
and which only the requesting agent may later spend. Agents may request and read; answering is
the engine's person-only act. The same pending request is returned instead of a second one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ...config import Config
from .. import attention_asks as AT
from ..ask import engine as E
from . import evidence as EV
from .canon import Canon

_CONTROL = EV.CONTROL  # one filter for the reason and the evidence


@dataclass(frozen=True)
class Filed:
    id: str
    #: False when an identical request was already waiting and is returned unchanged.
    new: bool
    digest: str


def untrusted(reason: str, limit: int) -> str:
    """The agent's words as one quoted, control-free, clipped line the person reads as data."""
    if limit <= 0:
        return '"(not shown)"'
    flat = _CONTROL.sub(" ", reason).strip()
    kept, marker = EV.clip(flat, limit)
    quoted = '"' + kept.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{quoted} {marker}" if marker else quoted


def render(
    canon: Canon,
    reason: str = "",
    limit: int = 300,
    uses: int = 1,
    ask_id: str = "",
    evidence: Sequence[str] = (),
) -> str:
    """The text the person answers: the canonical record, ddflow's own evidence lines, and the agent's quoted reason."""
    s = canon.site
    lines = [
        f"Approve gated command '{canon.verb}' for agent {canon.agent}?"
        + (f"  [request {ask_id}]" if ask_id else ""),
        f"  command : {s.command}",
        f"  item    : {canon.item or '-'}    target: {canon.target or '-'}",
        f"  acts on : {s.digest}",
        f"  digest  : {canon.digest()[:16]}  (the state is read again when the agent runs it)",
        f"  needs   : tier {s.tier}, assurance level L{s.min_level} or stronger; {uses} use(s)",
    ]
    if canon.args:
        lines.append("  args    : " + ", ".join(f"{k}={v}" for k, v in canon.args))
    lines.extend(_CONTROL.sub(" ", ln) for ln in evidence)  # a line cannot add lines
    lines.append(
        f"  agent's reason (untrusted, not part of the approval): "
        f"{untrusted(reason, limit) if reason.strip() else '(none given)'}"
    )
    return "\n".join(lines)


def command_of(canon: Canon, cfg: Config) -> E.Command:
    """What makes the ask a gated command's: verb, tier, level, one use, the use window, the record."""
    s = canon.site
    return E.Command(
        verb=canon.verb,
        tier=s.tier,
        min_level=s.min_level,
        uses=1,
        use_ttl_s=cfg.approvals.use_ttl_s,
        canon=canon.json(),
    )


def pending_for(state, canon: Canon, now: float | None = None) -> dict | None:
    """An open request for exactly this command by this agent, if one is waiting."""

    want = canon.digest()
    for row in E.pending(state, now):
        if (
            row["verb"] == canon.verb
            and row["digest"] == want
            and row["subject"] == canon.subject()
            and row["requested_by"] == canon.agent
        ):
            return row
    return None


def file(
    log,
    cfg: Config,
    state,
    canon: Canon,
    *,
    reason: str = "",
    now: float | None = None,
    auto: bool = False,
    dedupe: bool = True,
    extra: Callable[[], Sequence[str]] | None = None,
) -> Filed | None:
    """Request an approval for ``canon`` (or return the identical one still waiting).

    ``auto`` marks a filing the REFUSAL SITE makes on the agent's behalf: it honours
    `[approvals].auto_request` (D-RA-Q12) and returns None when that is off. ``dedupe``
    False files a NEW ask even when an identical one is still waiting: the retry-threshold
    rule refiles on purpose, so `refusals` counts each unanswered filing (Bf7c4b174ae)."""
    if auto and not cfg.approvals.auto_request:
        return None
    digest = canon.digest()
    if dedupe and (row := pending_for(state, canon, now)) is not None:
        return Filed(row["id"], False, digest)
    ask_id = E.new_ask_id()  # in the text: no two requests share a question, whatever their digest
    asked = E.request(
        log,
        cfg,
        ask_id=ask_id,
        subject=canon.subject(),
        text=render(
            canon,
            reason,
            cfg.approvals.reason_chars,
            uses=1,
            ask_id=ask_id,
            evidence=[
                *EV.lines(state, canon, cfg.approvals.reason_chars),
                # computed only now, for a NEW request: never part of the digest
                *(extra() if extra is not None else ()),
            ],
        ),
        digest=digest,
        now=now,
        command=command_of(canon, cfg),
    )
    AT.announce(log, cfg, asked.id)
    return Filed(asked.id, True, digest)
