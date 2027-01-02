"""`ddflow approvals ...` (RA-cli): request, list, show, approve, deny, revoke, withdraw.

Agents may request, list, show and withdraw their own; approve, deny and revoke are a PERSON's
acts, refused to every agent identity before anything is read or written (the ask engine
refuses them again). The person is shown the text ddflow rendered and answers with the digest
they saw, never the agent's description (D-RA-2)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..core import clock
from ..core import outcome as O
from ..core.handlers.asks import asks_of
from ..core.provenance import AGENT, OPERATOR, Origin, fence
from ..services import actors as A
from ..services.approvals import advice as AD
from ..services.approvals import audit as AU
from ..services.approvals import class_states as CS
from ..services.approvals import evidence as EV
from ..services.approvals import gate_skip as GS
from ..services.approvals import hints as HI
from ..services.approvals import policy as PO
from ..services.approvals import question as Q
from ..services.approvals import request as R
from ..services.approvals import state as PS
from ..services.approvals import view as V
from ..services.approvals._harness_scan import one_read
from ..services.approvals.canon import Canon, UnknownVerb
from ..services.gates import load_gates
from ._base import _load, events_of
from .ask_wake import ring

PS.register(GS.VERB, GS.provider)
PS.register("config.set", CS.config_set_provider)


def _commands(st, now: float) -> list[dict[str, Any]]:
    """Every ask, oldest first: a command approval (``verb``) and an open question (empty
    ``verb``) alike -- a question still needs a surface a person can read (B-question-ask-
    unreachable)."""
    return sorted(asks_of(st).values(), key=lambda r: r["requested_at"])


def _usable_until(row: dict[str, Any]) -> float | None:
    """When an answered approval stops being spendable (answered_at + `use_ttl_s`), or None
    when it has no use window (unanswered, or `use_ttl_s` 0)."""
    if row["state"] != "answered" or row["outcome"] != "approved":
        return None  # a denial is never spendable: no use window to report
    if row["use_ttl_s"] <= 0 or not row["answered_at"]:
        return None
    return clock.epoch(row["answered_at"], default=0.0) + row["use_ttl_s"]


def _status(row: dict[str, Any], now: float) -> str:
    if row["state"] == "answered" and row["type"] == "question":
        return "answered, delivered" if row["used"] else "answered"
    if row["state"] == "answered":
        word = row["outcome"] if row["outcome"] != "approved" else "approved"
        spent = f", {row['used']}/{row['uses']} used" if row["outcome"] == "approved" else ""
        usable = _usable_until(row)
        if word == "approved" and row["used"] < row["uses"] and usable and now > usable:
            # spending refuses it as stale past the use window (Bfe6f6dca6a): say so here
            return "stale: use window passed" + spent
        return word + spent
    return V.status(row, now)


def _line(row: dict[str, Any], now: float) -> str:
    word = "question" if row["type"] == "question" else "approval"
    usable = _usable_until(row)
    left = f"  usable until {clock.iso_at(usable)}" if usable and now <= usable else ""
    return f"{row['id']}  {_status_text(row, now):<14} {word:<9} {row['requested_by']:<14} {row['subject'][:70]}{left}"


def _status_text(row: dict[str, Any], now: float) -> str:
    status = _status(row, now)
    if winner := row.get("superseded_by"):
        return f"{status} by {winner}"
    return status


def approvals_list(repo: Path, *, all_rows: bool = False, agent: str = "") -> O.Outcome:
    _log, _cfg, st = _load(repo, agent)
    now = time.time()
    rows = _commands(st, now)
    if not all_rows:
        rows = [
            r for r in rows
            if V.status(r, now) == "pending" or (
                r["state"] == "answered" and r["used"] < r["uses"]
                and (r["type"] == "question" or r["outcome"] == "approved")
            )
        ]  # fmt: skip
    text = "\n".join(_line(r, now) for r in rows) or "no pending or unspent approvals"
    return O.ok("approvals.list", approvals=[_row(r, now) for r in rows], text=text)


def _pending_status(row: dict[str, Any], now: float) -> str:
    if V.status(row, now) == "pending":
        return f"expires {row['expires_at']}"
    return f"{_status(row, now)} (expires {row['expires_at']})"


def _answer_form(r: dict[str, Any]) -> str:
    return V.answer_form(r)


def approvals_pending(repo: Path, *, agent: str = "") -> O.Outcome:
    """The requests still waiting for a person, each with its digest and its answer form.

    This is the surface a remote operator reads before answering (also rendered in the brief
    and the status an MCP/chat surface carries): the digest here is what, together with the
    answer form, any person channel can answer against."""
    _log, _cfg, st = _load(repo, agent)
    now = time.time()
    rows = V.waiting_for_a_person(st, now)
    # the text carries the reason cut to `[approvals].reason_chars`; `show` has the whole of it
    out_rows = [
        {**{k: v for k, v in r.items() if k != "agent_reason"}, "answer": _answer_form(r)}
        for r in rows
    ]
    text = "\n".join(_pending_line(r, now) for r in rows) or "no approval requests pending"
    return O.ok("approvals.pending", approvals_pending=out_rows, text=text)


def _pending_line(r: dict[str, Any], now: float) -> str:
    form = _answer_form(r)
    first = (
        f"{r['id']}  question  for {r['requested_by']}  ({_pending_status(r, now)})"
        if r["type"] == "question"
        else f"{r['id']}  {r['verb']}  for {r['requested_by']}  ({_pending_status(r, now)})"
    )
    return f"{first}\n  digest : {r['digest']}\n  answer : {form}{_advice_lines(r)}"


def _advice_lines(row: dict[str, Any]) -> str:
    """Each recommendation on its own line, fenced as its author's words."""
    return "".join(
        "\n  recommended: " + fence("recommended", row["id"], role + text, Origin(AGENT, by))
        for by, role, text in Q.recommendations(row)
    )


def _row(r: dict[str, Any], now: float) -> dict[str, Any]:
    return {
        "id": r["id"], "verb": r["verb"], "agent": r["requested_by"], "status": _status(r, now),
        "tier": r["tier"], "min_level": r["min_level"], "digest": r["digest"],
        "expires_at": r["expires_at"], "answered_at": r["answered_at"],
        "used": r["used"], "uses": r["uses"],
        "usable_until": clock.iso_at(u) if (u := _usable_until(r)) else None,
        **({"superseded_by": r["superseded_by"]} if "superseded_by" in r else {}),
    }  # fmt: skip


def approvals_show(repo: Path, ask_id: str, *, agent: str = "") -> O.Outcome:
    _log, cfg, st = _load(repo, agent)
    row = asks_of(st).get(ask_id)
    if row is None:
        return O.failed("approvals.show", f"no ask {ask_id}")
    now = time.time()
    tail = f"\n  requested by: {row['requested_by']}"
    if row["type"] != "question":
        tail += "  (any identity may spend an answered approval of the same command)"
    tail += f"\n  status  : {_status_text(row, now)}  (expires {row['expires_at']})"
    question = row["type"] == "question"
    if question and row["options"]:  # an agent's words: fenced like its question
        options = " | ".join(row["options"])
        tail += "\n  options : " + fence(
            "options", ask_id, options, Origin(AGENT, row["requested_by"])
        )
    tail += _advice_lines(row)  # agents' words: fenced like a question's text
    if row["state"] == "answered":
        outcome = "answered" if question else row["outcome"]  # a chosen option is lane text
        who = (
            f"{outcome} by {row['answered_by']} via {row['via']}, level "
            f"L{V.verified_level(row, cfg)}"
        )
        if row["answered_at"]:
            who += f" at {row['answered_at'][:19]}"
        tail += f"\n  answered: {who}"
        if question:
            tail += f" ({Q.OWN_WORDS})" if Q.own_words(row) else ""
            tail += "\n  answer  : " + _answer_fence(row, cfg)
        if (usable := _usable_until(row)) is not None:
            tail += f"\n  usable until {clock.iso_at(usable)}"
    head = row["text"]
    approval = _row(row, now)
    if question:
        head = fence("question", ask_id, head, Origin(AGENT, row["requested_by"]))
    elif agent_reason := row.get("agent_reason"):
        head = EV.full_reason(head, agent_reason)
        approval["agent_reason"] = agent_reason
    return O.ok("approvals.show", approval=approval, text=head + tail)


def _answer_fence(row: dict[str, Any], cfg) -> str:
    """A question's answer as data: the operator's only while its proof holds."""
    why = Q.unproven(row, cfg)
    trust = Origin(AGENT if why else OPERATOR, row["answered_by"])
    body = Q.answer_text(row) + (f" (not proven: {why})" if why else "")
    return fence("answer", row["id"], body, trust)


def approvals_request(
    repo: Path,
    verb: str,
    *,
    item: str = "",
    target: str = "",
    reason: str = "",
    recommend: str = "",
    why: str = "",
    marked: list[str] | None = None,
    agent: str = "",
) -> O.Outcome:
    """An agent files the request itself (what a refusal does when `auto_request` is on).
    ``marked`` is MCP's form of ``recommend``: one choice ending "(Recommended)", the reason
    being why."""
    log, cfg, st = _load(repo, agent)
    provider = PS.PROVIDERS.get(verb)
    if provider is None:
        return O.failed(
            "approvals.request",
            f"'{verb}' cannot be requested by hand yet: run the command; its refusal files the "
            f"request (verbs with a request provider: {', '.join(sorted(PS.PROVIDERS)) or 'none'})",
        )
    if not reason.strip():
        return O.failed(
            "approvals.request",
            "a request needs a --reason: say what you are asking the operator to allow and why "
            "(the evidence from ddflow's state is added beside it)",
        )
    if marked:
        choices, mark = Q.split_recommended(marked)
        if len(choices) != 1 or not mark:
            return O.refused(
                "approvals.request",
                "with `verb`, `options` is one choice: 'approve (Recommended)' or "
                "'deny (Recommended)'",
            )
        recommend, why = mark.lower(), why or AD.clipped(cfg, reason)
    if refused := AD.problem(cfg, recommend, why):  # before filing: nothing half-filed
        return O.refused("approvals.request", refused)
    if verb == GS.VERB:
        gdef = load_gates(repo, cfg).get(target)
        if needless := GS.pointless(st, item, target, gdef):
            return O.refused("approvals.request", needless)
    try:
        canon = Canon(verb=verb, agent=log.agent_id, item=item, target=target,
                      state=provider(st, item, target, {}))  # fmt: skip
    except (UnknownVerb, ValueError) as exc:
        return O.failed("approvals.request", str(exc))
    filed = R.file(log, cfg, st, canon, reason=reason, dedupe=not PO.retry_armed(cfg, canon))
    # the request is filed by now: advice that cannot attach is said beside its id, not instead of it
    lost = AD.attach(log, cfg, filed.id, recommend, why) if recommend else ""
    note = f"; the recommendation was not attached: {lost}" if lost else ""
    # the operator expects one on every ask: say how, on either surface (not on an advised one)
    if not recommend and not Q.recommendations(asks_of(_load(repo, agent)[2])[filed.id]):
        note = (
            "; no recommendation is attached: add `--recommend approve|deny --why ...` (MCP: "
            "options=['approve (Recommended)'] or deny)"
        )
    word = "requested" if filed.new else "is still waiting"
    return O.ok(
        "approvals.request", id=filed.id, new=filed.new, digest=filed.digest,
        text=f"approval {filed.id} {word}: the operator's answer: {HI.terminal_answer(filed.id, canon.site.min_level)}{note}",
    )  # fmt: skip


def approvals_withdraw(repo: Path, ask_id: str, *, agent: str = "") -> O.Outcome:
    """The asker (or a person) takes back a request still waiting."""
    log, cfg, _st = _load(repo, agent)
    actor = A.resolve_actor(cfg, log.agent_id, requested_agent=agent)
    try:
        V.withdraw(log, ask_id, actor=actor)
    except V.AskRefused as exc:
        return O.refused("approvals.withdraw", str(exc))
    text = "\n".join([f"{ask_id} withdrawn", *ring(repo, agent=agent)])
    return O.ok("approvals.withdraw", id=ask_id, text=text)


def _more_hint(cfg, limit: int, locked_cap: int, total: int, *, for_warnings: bool = False) -> str:
    """The effective way to reveal hidden rows, without offering a lift the cap forbids."""
    if locked_cap and limit < locked_cap:
        return f"increase --limit (up to [output].max_rows={locked_cap})"
    if cfg.output.allow_full:
        return "--limit 0 for all" if for_warnings else f"use --limit {total}"
    if for_warnings:
        return "cap locked by [output].allow_full = false; raise [output].max_rows to see more"
    return "[output].allow_full = false; narrow with --since, --verb or --agent-filter"


def approvals_log(
    repo: Path,
    *,
    verb: str = "",
    agent_filter: str = "",
    since: str = "",
    limit: int | None = None,
    agent: str = "",
) -> O.Outcome:
    """The newest approvals in the audit timeline, and what looks wrong (RA-audit)."""
    _log, cfg, st = _load(repo, agent)
    limit = cfg.output.max_rows if limit is None else limit
    if limit < 0:
        return O.refused("approvals.log", f"limit must be 0 (all) or a positive count, got {limit}")
    locked_cap = 0
    if not cfg.output.allow_full:
        locked_cap = cfg.output.max_rows or type(cfg.output)().max_rows
        limit = locked_cap if not limit else min(limit, locked_cap)
    floor = 0.0
    if since:
        try:
            floor = clock.parse_ts(since).timestamp()
        except (ValueError, TypeError):
            return O.failed("approvals.log", f"--since {since!r} is not an ISO date or timestamp")
    with one_read():  # both passes share one read of the transcript stores (bug B64e4ac13f4)
        rows = AU.rows(st, cfg, verb=verb, agent=agent_filter, since=floor)
        warnings = AU.findings(st, cfg, events=events_of(st) or ())
    total = len(rows)
    if limit:
        rows = rows[-limit:]
    warnings_total = len(warnings)
    if limit:
        # Keep the generated order: mixed warning sources have no common timestamp;
        # "newest" describes approval requests, not these heterogeneous audit findings.
        warnings = warnings[:limit]
    warnings_hidden = warnings_total - len(warnings)
    hidden = total - len(rows)
    text = "\n".join(AU.line(r) for r in rows) or "no approval requests"
    if hidden:
        text += f"\n{hidden} more ({_more_hint(cfg, limit, locked_cap, total)})"
    if warnings:
        text += "\n\nCheck:\n  " + "\n  ".join(warnings)
        if warnings_hidden:
            how = _more_hint(cfg, limit, locked_cap, warnings_total, for_warnings=True)
            text += f"\n  {warnings_hidden} more warning(s) ({how})"
    return O.ok(
        "approvals.log", approvals=rows, warnings=warnings, total=total,
        shown=len(rows), hidden=hidden, warnings_total=warnings_total,
        warnings_shown=len(warnings), warnings_hidden=warnings_hidden, text=text,
    )  # fmt: skip
