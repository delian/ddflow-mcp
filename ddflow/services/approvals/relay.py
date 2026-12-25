"""The approvals relay for a control agent (AP-relay-batch): tidy what no longer needs a person,
then batch what still does into ONE AskUserQuestion input.

Only tidies and relays; nothing here answers or approves. A request is taken off the person's
list when it is moot, and the reason is recorded with the event:

* superseded by an identical command a standing policy or a person already approved (and that is
  not spent, or was answered after this request was filed);
* a duplicate: an identical NEWER request is waiting, so the older one is withdrawn;
* stale: waiting longer than ``[approvals].stale_after_s`` (it expires, as an ask does at its ttl).

A batch holds at most `MAX_QUESTIONS` questions (the AskUserQuestion tool's own limit), grouped by
asker and command, each question's text exactly the canonical text of ``harness.payload``.
"""

from __future__ import annotations

from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import APPROVAL, asks_of, same_command_request
from ...core.model import fold
from ..ask import engine as E
from ..logview import transaction_state
from . import harness as H
from . import hints

#: The AskUserQuestion tool takes at most this many questions in one call.
MAX_QUESTIONS = 4


def _covers(winner: dict[str, Any], need: int, cfg: Config) -> bool:
    """Whether ``winner``'s assurance meets ``need``, by the answer engine's own predicate: its
    verified level, or a registered exception (the typed tier-3 answer)."""
    if need <= 1:
        return True
    level = E.verified_level(winner, cfg)
    exception = E.ASSURANCE_EXCEPTIONS.get(winner["via"])
    return level >= need or (exception is not None and exception(winner, cfg, level))


def _winner(
    row: dict[str, Any], rows: list[dict[str, Any]], cfg: Config, now: float
) -> dict[str, Any] | None:
    """An approved, answered request for the identical command that still covers ``row``."""
    for w in rows:
        if w is row or w["state"] != E.ANSWERED or w["outcome"] != E.APPROVED:
            continue
        if not same_command_request(row, w):
            continue
        spent = w["used"] >= w["uses"]
        window = (
            w["use_ttl_s"] <= 0
            or now <= clock.epoch(w["answered_at"], default=0.0) + w["use_ttl_s"]
        )
        strong = _covers(w, row["min_level"], cfg)
        # a spent approval covers only what was already waiting when it was answered
        covers = not spent or w["answered_at"] >= row["requested_at"]
        if covers and window and strong:
            return w
    return None


def _reason(
    row: dict[str, Any], rows: list[dict[str, Any]], cfg: Config, now: float
) -> tuple[str, str, str]:
    """(event kind, why, winner id) when ``row`` is moot, else ("", "", "")."""
    if row["type"] == APPROVAL and (w := _winner(row, rows, cfg, now)):
        by = "a standing policy" if w["policy"] else f"{w['answered_by']}"
        why = f"superseded: {w['id']} approved the identical command ({by})"
        return "ask.withdrawn", why, w["id"]
    if row["type"] == APPROVAL:
        for newer in rows:
            if (
                newer["id"] != row["id"]
                and E.status(newer, now) == E.PENDING
                and newer["requested_at"] > row["requested_at"]
                and same_command_request(row, newer)
                and same_command_request(newer, row)
            ):
                return (
                    "ask.withdrawn",
                    f"duplicate: {newer['id']} is an identical newer request",
                    "",
                )
    limit = cfg.approvals.stale_after_s
    if limit > 0 and now - clock.epoch(row["requested_at"], default=0.0) > limit:
        return "ask.expired", f"stale: waiting longer than [approvals].stale_after_s ({limit}s)", ""
    return "", "", ""


def tidy(log, cfg: Config, *, by: str, now: float | None = None) -> list[dict[str, str]]:
    """Withdraw or expire every pending request that is moot; returns ``[{id, kind, reason}]``.
    Never answers one. Each close is decided again under the log's lock, so a request a person
    answered (or another relay closed) in the meantime is left alone and not reported."""
    at = clock.now_utc().timestamp() if now is None else now
    rows = list(asks_of(fold(log.read_all(), strict=False)).values())
    done: list[dict[str, str]] = []
    for row in sorted(rows, key=lambda r: r["requested_at"]):
        if E.status(row, at) != E.PENDING or not _reason(row, rows, cfg, at)[0]:
            continue
        with transaction_state(log) as state:
            fresh = list(asks_of(state).values())
            current = asks_of(state).get(row["id"])
            if current is None or E.status(current, at) != E.PENDING:
                continue
            kind, why, winner = _reason(current, fresh, cfg, at)
            if not kind:
                continue
            data = {"id": row["id"], "by": f"relay:{by}", "reason": why}
            if winner:
                data["superseded_by"] = winner
            log.append(kind, row["id"], data)
            done.append({"id": row["id"], "kind": kind.split(".")[1], "reason": why})
    return done


def batch(
    state, cfg: Config, *, limit: int = MAX_QUESTIONS, skip: dict[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:  # fmt: skip
    """One AskUserQuestion input for the oldest-grouped pending requests, and what is left over.
    ``skip`` maps an ask id to why this reader does not relay it."""
    skip = skip or {}
    rows = [r for r in E.pending(state, now) if r["id"] not in skip]
    above = [r for r in rows if r.get("min_level", 0) > H.LEVEL]
    typed = above if above and H.chat_t3(cfg) else []
    refused = [] if typed else above
    rows = [r for r in rows if r.get("min_level", 0) <= H.LEVEL]
    rows.sort(key=lambda r: (r["requested_by"], r["verb"], r["requested_at"]))
    chosen, rest = (
        rows[: max(1, min(limit, MAX_QUESTIONS))],
        rows[max(1, min(limit, MAX_QUESTIONS)) :],
    )
    questions = [H.payload(r, cfg, state=state)["questions"][0] for r in chosen]
    return {
        "input": {"questions": questions} if questions else {},
        "ids": [r["id"] for r in chosen],
        "groups": [
            {"id": r["id"], "agent": r["requested_by"], "verb": r["verb"] or "question"}
            for r in chosen
        ],
        "more": len(rest),
        "unsupported": [{"id": r["id"], "why": H.t3_refusal(r)} for r in refused],
        "typed": [
            {
                "id": r["id"],
                "say": "where your driver delta says ddflow reads typed answers, post what "
                f"`ddflow approvals show {r['id']}` prints, keep working, and the person types "
                f"`approve {r['id']} <first {cfg.approvals.min_digest_chars}+ digest characters>` "
                f"(or `deny ...`) in their own chat; then run `ddflow approvals relay --attest`, "
                f"which records it. {hints.TYPED_ONLY_ELSEWHERE}",
            }
            for r in typed
        ],
    }
