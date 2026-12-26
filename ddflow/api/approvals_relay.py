"""`approvals relay` (AP-relay-batch): the control agent's one call per round.

Attest what the person answered, withdraw or expire what became moot, then print the next
batch (at most four questions) as ONE AskUserQuestion input. It never answers or approves: the
attest step reads the harness-written transcript exactly as `approvals attest --all` does."""

from __future__ import annotations

import json
from pathlib import Path

from ..core import outcome as O
from ..core.model import fold
from ..services.approvals import hints as HI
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


def _batch_text(data: dict, lines: list[str]) -> str:
    """What the control agent is told: the notes, the AskUserQuestion input when a batch is
    ready, and every request that waits for another channel (typed T3, user-run session)."""
    out = list(lines)
    if data["ids"]:
        more = (
            f" {data['more']} more wait: run this again after the answers." if data["more"] else ""
        )
        out.append(
            "Post these requests to the person now, in a plain message, unaltered (each question "
            "carries its request id and digest), and keep working. "
            + HI.WHILE_OPEN.format(id="ID")
            + f" ID is each of {', '.join(data['ids'])}."
            + " `input` is for the dialog: put it in AskUserQuestion only when nothing else is left to do and your driver delta says ddflow reads its answers. Where "
            "ddflow reads no chat answer, the person runs `ddflow approvals approve ID --digest DIGEST` "
            "(or `deny`; for a question `ddflow approvals answer ID --text ANSWER`) in their own "
            "terminal. After answers in the chat run `ddflow approvals relay --attest` "
            "(it attests "
            f"each answered one, tidies, and prints the next batch).{more}\n"
            + json.dumps(data["input"], indent=2, ensure_ascii=False)
        )
    out += [f"{t['id']}: {t['say']}" for t in data["typed"]]
    out += [f"{u['id']}: {u['why']}" for u in data["skipped"]]
    return "\n".join(out)


def _result(data: dict, lines: list[str]) -> O.Outcome:
    shown = _batch_text(data, lines)
    if data["refused"]:
        why = "; ".join(f"{r['id']}: {r['reason']}" for r in data["refused"])
        reason = f"{len(data['attested'])} attested; {len(data['refused'])} refused -- {why}"
        return O.refused("approvals.relay", f"{reason}\n{shown}", **data, text=shown)
    waits = data["ids"] or data["typed"] or data["skipped"]
    if waits or data["attested"] or data["withdrawn"]:
        return O.ok("approvals.relay", **data, text=shown or "nothing is waiting for a person")
    return O.nothing("approvals.relay", "nothing is waiting for a person", **data)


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
    known = {u["id"] for u in out["unsupported"]}  # reported as skipped, not as a refusal
    refused = [r for r in refused if r["id"] not in known]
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
