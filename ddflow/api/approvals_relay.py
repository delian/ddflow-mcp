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
from ..services.ask import engine as E
from . import approvals_harness as AH
from . import controllers as CA
from ._base import _load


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
        return O.refused("approvals.relay", "the harness channel is off ([approvals].accept_harness)")
    attested: list[str] = []
    refused: list[dict[str, str]] = []
    notes: list[str] = []
    if attest:
        got = AH.approvals_attest_all(repo, agent=agent)
        ids = got.data.get("id") or []
        attested = [ids] if isinstance(ids, str) else list(ids)
        refused = list(got.data.get("refused") or [])
        if got.data.get("text"):
            notes.append(str(got.data["text"]))
    withdrawn = RL.tidy(log, cfg, by=agent or log.agent_id or "relay")
    state = fold(log.read_all(), strict=False)
    waiting = E.pending(state)
    theirs = CA.users_own(cfg, log, {r["requested_by"] for r in waiting})
    skip = {r["id"]: theirs[r["requested_by"]] for r in waiting if r["requested_by"] in theirs}
    out = RL.batch(state, cfg, limit=limit, skip=skip)
    data = {
        **out,
        "attested": attested,
        "refused": refused,
        "withdrawn": withdrawn,
        "skipped": [{"id": i, "why": f"a user-run session ({c}) answers it"} for i, c in skip.items()],
    }
    lines = [*notes, *[f"{w['id']} {w['kind']}: {w['reason']}" for w in withdrawn]]
    if not out["ids"]:
        text = "\n".join([*lines, "nothing is waiting for a person"])
        return O.ok("approvals.relay", **data, text=text) if (attested or withdrawn) else O.nothing(
            "approvals.relay", "nothing is waiting for a person", **data
        )
    more = f" {out['more']} more wait: run this again after the answers." if out["more"] else ""
    lines.append(
        "Put `input` to the person with AskUserQuestion, unaltered (each question carries its "
        "request id and digest), then run `ddflow approvals relay --attest` (it attests each "
        f"answered one, tidies, and prints the next batch).{more}\n"
        + json.dumps(out["input"], indent=2, ensure_ascii=False)
    )
    return O.ok("approvals.relay", **data, text="\n".join(lines))
