"""`approvals relay` (AP-relay-batch): the control agent's one call per round.

Attest what the person answered, withdraw or expire what became moot, then print the next
batch (at most four questions) as ONE AskUserQuestion input. It never answers or approves: the
attest step reads the harness-written transcript exactly as `approvals attest --all` does."""

from __future__ import annotations

import json
from pathlib import Path

from ..core import outcome as O
from ..core.model import fold
from ..services.approvals import relay as RL
from ..services.approvals import view as V
from . import approvals_harness as AH
from . import controllers as CA
from ._base import _load


def _attest_step(repo: Path, agent: str) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """Attest every answered request: (attested ids, refusals, text lines)."""
    got = AH.approvals_attest_all(repo, agent=agent)
    ids = got.data.get("id") or []
    attested = [ids] if isinstance(ids, str) else list(ids)
    text = [str(got.data["text"])] if got.data.get("text") else []
    return attested, list(got.data.get("refused") or []), text


def _result(data: dict, lines: list[str]) -> O.Outcome:
    out = data
    if data["refused"]:
        why = "; ".join(f"{r['id']}: {r['reason']}" for r in data["refused"])
        text = "\n".join([*lines, *(t["say"] for t in data["typed"])])
        return O.refused(
            "approvals.relay",
            f"{len(data['attested'])} attested; {len(data['refused'])} refused -- {why}",
            **data,
            text=text,
        )
    if not out["ids"] and (data["typed"] or out["unsupported"]):
        lines.extend(f"{t['id']}: {t['say']}" for t in data["typed"])
        lines.extend(f"{u['id']}: {u['why']}" for u in out["unsupported"])
        return O.ok("approvals.relay", **data, text="\n".join(lines))
    if not out["ids"]:
        text = "\n".join([*lines, "nothing is waiting for a person"])
        if data["attested"] or data["withdrawn"]:
            return O.ok("approvals.relay", **data, text=text)
        return O.nothing("approvals.relay", "nothing is waiting for a person", **data)
    more = f" {out['more']} more wait: run this again after the answers." if out["more"] else ""
    lines.append(
        "Put `input` to the person with AskUserQuestion, unaltered (each question carries its "
        "request id and digest), then run `ddflow approvals relay --attest` (it attests each "
        f"answered one, tidies, and prints the next batch).{more}"
        + "".join(f"\n{t['id']}: {t['say']}" for t in data["typed"])
        + "".join(f"\n{u['id']}: {u['why']}" for u in out["unsupported"])
        + "\n"
        + json.dumps(out["input"], indent=2, ensure_ascii=False)
    )
    return O.ok("approvals.relay", **data, text="\n".join(lines))


def approvals_relay(
    repo: Path, *, attest: bool = False, limit: int = RL.MAX_QUESTIONS, agent: str = ""
) -> O.Outcome:
    """Tidy, then batch what still waits for a person. ``attest`` first records the answered."""
    if not 1 <= limit <= RL.MAX_QUESTIONS:
        return O.refused(
            "approvals.relay", f"--limit is 1 to {RL.MAX_QUESTIONS} (the question tool's own cap)"
        )
    log, cfg, _st = _load(repo, agent)
    if not cfg.approvals.accept_harness:
        return O.refused(
            "approvals.relay", "the harness channel is off ([approvals].accept_harness)"
        )
    attested, refused, notes = _attest_step(repo, agent) if attest else ([], [], [])
    withdrawn = RL.tidy(log, cfg, by=agent or log.agent_id or "relay")
    state = fold(log.read_all(), strict=False)
    waiting = V.waiting_for_a_person(state)
    theirs = CA.users_own(cfg, log, {r["requested_by"] for r in waiting})
    skip = {r["id"]: theirs[r["requested_by"]] for r in waiting if r["requested_by"] in theirs}
    out = RL.batch(state, cfg, limit=limit, skip=skip)
    data = {
        **out,
        "attested": attested,
        "refused": refused,
        "withdrawn": withdrawn,
        "skipped": [
            {"id": i, "why": f"a user-run session ({c}) answers it"} for i, c in skip.items()
        ]
        + out["unsupported"],
    }
    return _result(data, [*notes, *[f"{w['id']} {w['kind']}: {w['reason']}" for w in withdrawn]])
