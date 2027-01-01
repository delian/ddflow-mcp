"""The approvals relay for a control agent (AP-relay-batch): tidy what no longer needs a person,
then lay out what still does in AskUserQuestion dialogs, every request in one of them.

Only tidies and relays; nothing here answers or approves. A request is taken off the person's
list when it is moot, and the reason is recorded with the event:

* superseded by an identical command a standing policy or a person already approved (and that is
  not spent, or was answered after this request was filed);
* a duplicate: an identical NEWER request is waiting, so the older one is withdrawn;
* stale: an approval that waited longer than ``[approvals].stale_after_s`` and whose lane is gone.

Age closes no question, and nothing of a live lane (B-relay-drops-waiting-requests). A dialog holds
at most `MAX_QUESTIONS` questions (the AskUserQuestion tool's own limit), each question's text
exactly the canonical text of ``harness.payload``: the live lanes' first, then the oldest.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import APPROVAL, EXPIRED, QUESTION, asks_of, same_command_request
from ...core.model import fold
from ..ask import engine as E
from ..logview import transaction_state
from . import harness as H
from . import hints

#: The AskUserQuestion tool takes at most this many questions in one call.
MAX_QUESTIONS = 4
#: The most characters of dialogs in one answer (a shell shows a command's output only so far). One
#: dialog is always laid out.
RELAY_CHARS = 24000
#: So long a question that ended unanswered is named, so that its asker can file it again.
UNANSWERED_FOR = timedelta(days=7)
#: The most characters of a request that is named and not printed whole.
FIRST_WORDS = 100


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
    row: dict[str, Any],
    rows: list[dict[str, Any]],
    cfg: Config,
    now: float,
    live: Collection[str] | None = None,
) -> tuple[str, str, str]:
    """(event kind, why, winner id) when ``row`` is moot, else ("", "", ""). ``live``: the agents
    that still run; None when nobody can say, and then age closes nothing."""
    if row["type"] != APPROVAL:
        return "", "", ""  # a question waits for its answer, however old it is
    if w := _winner(row, rows, cfg, now):
        by = "a standing policy" if w["policy"] else f"{w['answered_by']}"
        why = f"superseded: {w['id']} approved the identical command ({by})"
        return "ask.withdrawn", why, w["id"]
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
    if live is None or row["requested_by"] in live:
        return "", "", ""
    limit = cfg.approvals.stale_after_s
    if limit > 0 and now - clock.epoch(row["requested_at"], default=0.0) > limit:
        why = (
            f"stale: waiting longer than [approvals].stale_after_s ({limit}s), and "
            f"{row['requested_by']} no longer runs; if it is still wanted, the lane must ask again"
        )
        return "ask.expired", why, ""
    return "", "", ""


def tidy(
    log, cfg: Config, *, by: str, now: float | None = None,
    live: Collection[str] | None = None, spare: Collection[str] = (),
) -> list[dict[str, str]]:  # fmt: skip
    """Withdraw or expire every pending request that is moot; returns ``[{id, kind, reason}]``.
    ``live``: see `_reason`. ``spare``: ids that are left alone whatever they are. Never answers
    one. Each close is decided again under the log's lock, so a request a person
    answered (or another relay closed) in the meantime is left alone and not reported."""
    at = clock.now_utc().timestamp() if now is None else now
    rows = list(asks_of(fold(log.read_all(), strict=False)).values())
    done: list[dict[str, str]] = []
    for row in sorted(rows, key=lambda r: r["requested_at"]):
        if row["id"] in spare or E.status(row, at) != E.PENDING:
            continue
        if not _reason(row, rows, cfg, at, live)[0]:
            continue
        with transaction_state(log) as state:
            fresh = list(asks_of(state).values())
            current = asks_of(state).get(row["id"])
            if current is None or E.status(current, at) != E.PENDING:
                continue
            kind, why, winner = _reason(current, fresh, cfg, at, live)
            if not kind:
                continue
            data = {"id": row["id"], "by": f"relay:{by}", "reason": why}
            if winner:
                data["superseded_by"] = winner
            log.append(kind, row["id"], data)
            done.append({"id": row["id"], "kind": kind.split(".")[1], "reason": why})
    return done


def first_words(row: dict[str, Any]) -> str:
    """The beginning of what ``row`` asks, in one line."""
    text = " ".join(row["text"].split())
    return text if len(text) <= FIRST_WORDS else f"{text[: FIRST_WORDS - 3]}..."


def unanswered(state, now: float | None = None) -> list[dict[str, str]]:
    """The questions that ended without an answer in the last `UNANSWERED_FOR` and were not filed
    again with the same text, the oldest first."""
    at = clock.now_utc().timestamp() if now is None else now
    asked = [r for r in asks_of(state).values() if r["type"] == QUESTION]
    newest = {r["text"]: r["id"] for r in sorted(asked, key=lambda r: r["requested_at"])}
    out = []
    for r in sorted(asked, key=lambda r: r["requested_at"]):
        ended = clock.epoch(r["answered_at"] or r["expires_at"], default=0.0)
        recent = at - ended <= UNANSWERED_FOR.total_seconds()
        if E.status(r, at) == EXPIRED and recent and newest[r["text"]] == r["id"]:
            out.append({"id": r["id"], "agent": r["requested_by"], "text": first_words(r)})
    return out


def printed(dialog: dict[str, Any]) -> str:
    """One dialog as it is printed, which is what `RELAY_CHARS` counts."""
    return json.dumps(dialog["input"], indent=2, ensure_ascii=False)


def _dialogs(
    rows: list[dict[str, Any]], cfg: Config, state, limit: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``rows`` in dialogs of ``limit`` questions, as many as `RELAY_CHARS` holds and
    at least one; and the rows beyond it."""
    out: list[dict[str, Any]] = []
    size = 0
    for start in range(0, len(rows), limit):
        part = rows[start : start + limit]
        questions = [H.payload(r, cfg, state=state)["questions"][0] for r in part]
        dialog = {"ids": [r["id"] for r in part], "input": {"questions": questions}}
        size += len(printed(dialog))
        if out and size > RELAY_CHARS:
            return out, rows[start:]
        out.append(dialog)
    return out, []


def batch(
    state, cfg: Config, *, limit: int = MAX_QUESTIONS, skip: Mapping[str, str] | None = None,
    now: float | None = None, lanes: Collection[str] = (),
) -> dict[str, Any]:  # fmt: skip
    """Every pending request the chat can answer: ``dialogs`` of at most ``limit`` questions, those
    of the live ``lanes`` first, then the oldest; ``beyond`` names what the size bound left out.
    ``input``, ``ids``, ``groups`` and ``more`` are of the first dialog. ``skip`` maps an ask id to
    why this reader does not relay it."""
    skip = skip or {}
    rows = [r for r in E.pending(state, now) if r["id"] not in skip]
    above = [r for r in rows if r.get("min_level", 0) > H.LEVEL]
    typed = above if above and H.chat_t3(cfg) else []
    refused = [] if typed else above
    rows = [r for r in rows if r.get("min_level", 0) <= H.LEVEL]
    rows.sort(key=lambda r: (r["requested_by"] not in lanes, r["requested_at"], r["id"]))
    limit = max(1, min(limit, MAX_QUESTIONS))
    dialogs, beyond = _dialogs(rows, cfg, state, limit)
    first = dialogs[0] if dialogs else {"ids": [], "input": {}}
    return {
        **first,
        "dialogs": dialogs,
        "beyond": [
            {"id": r["id"], "agent": r["requested_by"], "text": first_words(r)} for r in beyond
        ],
        "unanswered": unanswered(state, now),
        "groups": [
            {"id": r["id"], "agent": r["requested_by"], "verb": r["verb"] or "question"}
            for r in rows[:limit]
        ],
        "more": len(rows[limit:]),
        "unsupported": [{"id": r["id"], "why": H.t3_refusal(r)} for r in refused],
        "typed": [
            {
                "id": r["id"],
                "say": hints.typed_only(
                    r["id"],
                    f"{cfg.approvals.min_digest_chars}+ ",
                    "ddflow approvals relay --attest",
                ),
            }
            for r in typed
        ],
    }
