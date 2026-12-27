"""The overrides on the record (RA-audit-wire-2, D-RA-5): every gate or refusal set aside, and who
approved it at which level. One reader over the event log and the ask fold, shared by
`ddflow gate list --overrides` and the `doctor` notes (r-reuse-core). It carries ids, names,
levels, counts and times -- never an approval's answer text, proof or any secret value."""

from __future__ import annotations

from typing import Any

from ...core.handlers.asks import asks_of
from .. import ledger as LG
from ..ask import engine as E
from . import harness as H
from ._harness_scan import one_read

FORCED = "forced completion"
SKIP = "gate skip"
APPROVED_SKIP = "approved gate skip"
CLAIM_FORCE = "claim force"
RELAYED = "relayed consent"
TYPED = "typed-chat T3 use"
_FORGED_SHOWN = 5  #: decision ids a forged-trust note names before "+N more"
KINDS = (FORCED, SKIP, APPROVED_SKIP, CLAIM_FORCE, TYPED, RELAYED)


def _who(stamp: dict[str, Any]) -> dict[str, Any]:
    return {
        "approver": str(stamp.get("approved_by", "")),
        "channel": str(stamp.get("via", "")),
        "level": stamp.get("level") or 0,
        "grade": str(stamp.get("grade", "")),
        "ask": str(stamp.get("ask", "")),
    }


def _row(kind: str, item: str, gate: str, by: str, at: str, stamp: dict[str, Any], detail: str):
    return {"kind": kind, "item": item, "gate": gate, "by": by, "at": at, "detail": detail,
            **_who(stamp)}  # fmt: skip


def _of_event(ev) -> dict[str, Any] | None:
    d = ev.data or {}
    if ev.kind == "item.completed" and d.get("forced"):
        named = "; ".join(str(x) for x in d.get("overridden") or []) or "(nothing named)"
        who = f"{LG.overrider(d)} "
        return _row(
            FORCED,
            ev.subject,
            "",
            ev.agent,
            ev.ts,
            d.get("approval") or d,
            f"{who}overrode: {named}",
        )
    if ev.kind == "gate.skipped":
        stamp = (d.get("evidence") or {}).get("approval") or {}
        return _row(APPROVED_SKIP if stamp else SKIP, ev.subject, str(d.get("gate", "")),
                    str(d.get("by") or ev.agent), ev.ts, stamp, str(d.get("reason", "")))  # fmt: skip
    if ev.kind == "skew.overridden":
        return _row(RELAYED, ev.subject, "", ev.agent, ev.ts, {}, "skew.overridden")
    return None


def _of_asks(state, cfg) -> list[dict[str, Any]]:
    out = []
    for ask in asks_of(state).values():
        if not ask["consumed"]:
            continue
        level = E.verified_level(ask, cfg)  # once per ask: it searches the transcripts
        for c in ask["consumed"]:
            stamp = {"approved_by": ask["answered_by"], "via": ask["via"], "ask": ask["id"],
                     "level": level, "grade": c["grade"]}  # fmt: skip
            kinds = [CLAIM_FORCE] * (c["verb"] == "claim.force")
            kinds += [TYPED] * (c["grade"] == H.GRADE_T3_CHAT)
            out += [_row(k, ask["subject"], "", c["by"], c["at"], stamp, c["verb"]) for k in kinds]
    return out


def rows(events, state, cfg) -> list[dict[str, Any]]:
    """Every override, oldest first."""
    out = [r for r in map(_of_event, events) if r]
    with one_read():
        return sorted(out + _of_asks(state, cfg), key=lambda r: r["at"])


def line(r: dict[str, Any]) -> str:
    who = f" approved by {r['approver']} via {r['channel']} L{r['level']}" if r["approver"] else ""
    where = f" {r['item']}" + (f".{r['gate']}" if r["gate"] else "")
    ask = f", approval {r['ask']}" if r["ask"] else ""
    return f"{r['at'][:19]}  {r['kind']}{where} by {r['by']}{who}{ask}: {r['detail']}".rstrip(": ")


def notes(events, state, cfg) -> list[str]:
    """One doctor note per kind present: how many, and the latest (recency, by whom)."""
    found = rows(events, state, cfg)
    out = forged_trust_notes(events)
    for kind in KINDS:
        mine = [r for r in found if r["kind"] == kind]
        if mine:
            last = mine[-1]
            out.append(
                f"approvals audit: {len(mine)} {kind}(s), latest {last['at'][:19]} by {last['by']}"
                f"{' on ' + last['item'] if last['item'] else ''}"
            )
    return out


def forged_trust_notes(events) -> list[str]:
    """A decision recorded as the operator's with no answered ask behind it (B77e80b2991): it
    was stored as an agent's, and says so here with the remedy."""
    ids = [
        ev.subject
        for ev in events
        if ev.kind == "decision.recorded" and (ev.data or {}).get("claimed_by")
    ]
    if not ids:
        return []
    shown = ", ".join(ids[:_FORGED_SHOWN]) + (
        f" (+{len(ids) - _FORGED_SHOWN} more)" if len(ids) > _FORGED_SHOWN else ""
    )
    return [
        f"forged trust: {len(ids)} decision(s) claimed by=operator with no answered ask and "
        f"were stored as an agent's: {shown}. Put the question to the operator (`ddflow "
        "approvals ask <Q>`), then re-record with `--ask <Q>` once they have answered"
    ]
