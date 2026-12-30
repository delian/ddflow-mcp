"""The audit view of approvals (RA-audit, D-RA-5): who asked for what, who answered over which
channel at which level, what was spent, and what looks wrong.

`rows` is the timeline `ddflow approvals log` prints; `findings` is what `doctor` should warn about
(a hand-written answer with no proof, an approval left to expire unspent, a spend below the
verb's level, and the standing limits of the channels in use). All read the fold only."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import ANSWERED, asks_of
from ..ask import engine as E
from ..away import window as AW
from . import harness as H
from . import policy as PO
from . import question as Q
from . import relayed as RL
from . import sites
from . import why as WH
from ._harness_scan import one_read

_SECONDS_PER_MINUTE = 60


def _commands(state) -> list[dict[str, Any]]:
    return sorted(
        (r for r in asks_of(state).values() if r["verb"] or r["type"] == "question"),
        key=lambda r: r["requested_at"],
    )


@one_read()  # each answer is re-verified against the transcripts (bug B64e4ac13f4)
def rows(
    state,
    cfg: Config,
    *,
    verb: str = "",
    agent: str = "",
    since: float = 0.0,
    now: float | None = None,
) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    out = []
    for r in _commands(state):
        if (verb and (r["verb"] or r["type"]) != verb) or (agent and r["requested_by"] != agent):
            continue
        if clock.epoch(r["requested_at"], default=0.0) < since:
            continue
        out.append(
            {
                "id": r["id"],
                "verb": r["verb"] or r["type"],
                "agent": r["requested_by"],
                "requested_at": r["requested_at"],
                "answered_at": r["answered_at"] if r["state"] == ANSWERED else "",
                "status": E.status(r, now),
                "tier": r["tier"],
                "min_level": r["min_level"],
                "digest": r["digest"][:16],
                "outcome": r["outcome"],
                "approver": r["answered_by"] if r["state"] == ANSWERED else "",
                "channel": r["via"] if r["state"] == ANSWERED else "",
                "level": E.verified_level(r, cfg) if r["state"] == ANSWERED else 0,
                "used": r["used"],
                "uses": r["uses"],
                "spent_by": [c["by"] for c in r["consumed"]],
                "notify": r["notify"],
                **(
                    {"recommended": adv, "recommendations": Q.advised(r)}
                    if (adv := Q.recommendation(r))
                    else {}
                ),
                **WH.tag(r, cfg),
            }
        )
    return out


def line(r: dict[str, Any]) -> str:
    who = f" by {r['approver']} via {r['channel']} L{r['level']}" if r["approver"] else ""
    spent = f", spent {r['used']}/{r['uses']}" if r["outcome"] == E.APPROVED else ""
    note = "  NOTIFIED" if r.get("notify") else ""
    note += f"  [{r['class']}{' automatic' if r['automatic'] else ''}]" if "class" in r else ""
    note += "  ANOMALY" if r.get("anomaly") else ""
    note += f"  recommended: {r['recommended']}" if r.get("recommended") else ""
    return (
        f"{r['requested_at'][:19]}  {r['id']}  {r['verb']:<24} {r['agent']:<14} "
        f"{r['status']}{' ' + r['outcome'] if r['outcome'] else ''}{who}{spent}{note}  {r['digest']}"
    )


def _typed_t3_uses(r: dict[str, Any]) -> list[str]:
    """One warning per spend of a tier-3 act on a typed chat answer (D-RA-T3-chat), every time."""
    return [
        f"{r['id']} ({r['verb']}): a tier-3 act spent by {c['by']} on a TYPED chat "
        f"answer from {r['answered_by']} -- grade {H.GRADE_T3_CHAT}, no stronger than L2: "
        "the transcript is writable by the agent's own user"
        for c in r["consumed"]
        if c["grade"] == H.GRADE_T3_CHAT
    ]


def _window_note(state, cfg: Config, now: float) -> list[str]:
    line = PO.window_line(state, cfg, now)
    return [*([line] if line else []), *AW.notes(state, cfg, now)]


@one_read()  # each answer is re-verified against the transcripts (bug B64e4ac13f4)
def findings(state, cfg: Config, *, now: float | None = None, events=()) -> list[str]:
    """What an operator should be told, one line each. ``events``: the log's events, so a relayed
    consent (D-RA-Q2: `upgrade --self`, `plan confirm`, the skew override) is warned about once
    per use; without them only the skew overrides, which the fold holds, are."""
    now = time.time() if now is None else now
    out: list[str] = []
    for r in _commands(state):
        if r["state"] != ANSWERED or r["outcome"] != E.APPROVED:
            continue
        verdict = E.judge(r, r["digest"])
        if not verdict.ok and not r["policy"]:  # a standing rule's answer is no person's by design
            out.append(
                f"{r['id']} ({r['verb']}): an approved answer without proof -- {verdict.reason} "
                "(written by hand?); it cannot be spent"
            )
        level = E.verified_level(r, cfg)
        out.extend(_typed_t3_uses(r))
        if r["used"] and level < r["min_level"] and not H.typed_t3(r, cfg, level):
            out.append(
                f"{r['id']} ({r['verb']}) was spent at level L{level}, below the L{r['min_level']} "
                "its tier needs"
            )
        if r["notify"] and r["answered_by"] == f"policy:{PO.RETRY_RULE_ID}":
            out.append(
                f"{r['id']} ({r['verb']}): auto-approved by standing rule {PO.RETRY_RULE_ID} "
                f"after {r['notify']} unanswered refusal(s) -- the operator is notified here "
                "instead of asked again"
            )
        left = clock.epoch(r["answered_at"], default=0.0) + r["use_ttl_s"] - now
        if r["used"] < r["uses"] and r["use_ttl_s"] and left < cfg.approvals.expiry_warn_s:
            when = "expired unused" if left <= 0 else "will expire unused within minutes"
            out.append(f"{r['id']} ({r['verb']}) approved by {r['answered_by']} {when}")
    by_rule: dict[str, int] = {}
    for r in _commands(state):
        if r["policy"]:
            by_rule[r["answered_by"]] = by_rule.get(r["answered_by"], 0) + 1
    out += [
        f"{n} approval(s) granted by standing rule {who} (not a person)"
        for who, n in sorted(by_rule.items())
    ]
    out.extend(_window_note(state, cfg, now))
    out.extend(_red_base_note(cfg, state, now))
    out.extend(RL.uses(events, state))
    out.extend(standing_notes(cfg, state))
    return out


def expiring(state, cfg: Config, *, now: float, agent: str = "") -> list[str]:
    """Answered approvals still usable, within the configured warning window.

    Unlike audit findings, this is lane-targeted: it names only the requesting lane and
    the command form that spends the answer. Expired approvals are omitted, never relabeled
    as commands the lane should still try.
    """
    warning = cfg.approvals.expiry_warn_s
    if warning <= 0:
        return []
    out: list[str] = []
    for r in _commands(state):
        if r["state"] != ANSWERED or r["outcome"] != E.APPROVED:
            continue
        if r["used"] >= r["uses"] or r["use_ttl_s"] <= 0:
            continue
        left = clock.epoch(r["answered_at"], default=0.0) + r["use_ttl_s"] - now
        if left <= 0 or left > warning:
            continue
        site = sites.BY_VERB.get(r["verb"])
        command = site.command if site and site.command else r["verb"]
        remaining = (
            f"{max(1, int(left))} more second(s)"
            if left < _SECONDS_PER_MINUTE
            else f"{max(1, int(left // _SECONDS_PER_MINUTE))} more minute(s)"
        )
        out.append(
            f"{r['requested_by']} has approval {r['id']} ({r['verb']}) usable for "
            f"{remaining}; spend it by rerunning `{command} --approval {r['id']}`"
        )
    return out


def expiring_brief(state, cfg: Config, *, now: float, agent: str = "") -> str:
    """The lane/brief block for answered approvals nearing their use window."""
    lines = expiring(state, cfg, now=now, agent=agent)
    block = "\n\n## Approvals nearing expiry\n\n" + "\n".join(f"- {line}" for line in lines)
    windows = [w for w in (PO.window_line(state, cfg, now), *AW.lines(state, cfg, now)) if w]
    said = "".join(f"\n- {w}" for w in windows)
    return (block if lines else "") + (f"\n\n## Standing window\n{said}" if said else "")


def standing_notes(cfg: Config, state) -> list[str]:
    """The honest limits of the channels in use (D-RA-Q5, D-RA-Q6), once each."""
    notes = []
    if H.chat_t3(cfg):
        notes.append(
            "approvals: tier-3 acts may be approved by a TYPED chat answer ([approvals]."
            "accept_chat_for_t3, set on this machine): rated L2-typed, no stronger than L2 -- "
            "suitable for a solo operator only"
        )
    elif cfg.approvals.accept_chat_for_t3:
        notes.append(
            "approvals: accept_chat_for_t3 is set but not in effect (it counts only in "
            ".ddflow/local/config.toml and not when forbid_chat_for_t3 is set)"
        )
    if cfg.approvals.accept_harness:
        notes.append(
            "approvals: chat answers (AskUserQuestion, typed) are read from the session transcript, "
            "which the agent's own user can edit; they show a person answered, they do not prove it"
        )
    if not H.chat_t3(cfg):
        notes.append(
            "approvals: no approval signer pinned -- T3 acts (command reviewers, the approval "
            "configuration) are rated no stronger than L1 on a single-user host and stay terminal-only"
        )
    else:
        notes.append(
            "approvals: no approval signer pinned -- the approval configuration stays terminal-only; "
            "a command reviewer is the one T3 act a typed chat answer may approve (L2-typed)"
        )
    return notes


def _red_base_note(cfg: Config, state, now: float) -> list[str]:
    """The note that the base branch is red, once automatic baseline-red acceptances reach
    `[gates].baseline_red_rate_warn` in a day (D-baseline-red-auto-accept)."""
    recent = sum(
        1
        for r in _commands(state)
        if r["policy"]
        and r["answered_by"] == "policy:baseline_red_auto"
        and now - clock.epoch(r["answered_at"], default=0.0) <= timedelta(days=1).total_seconds()
    )
    if cfg.gates.baseline_red_rate_warn <= 0 or recent < cfg.gates.baseline_red_rate_warn:
        return []
    return [
        f"the base branch is red: {recent} baseline-red partial(s) were accepted automatically "
        "in the last 24 hours ([gates].baseline_red_rate_warn); fix the bugs tagged "
        "baseline-red (`ddflow bug list`) so gates can pass again"
    ]
