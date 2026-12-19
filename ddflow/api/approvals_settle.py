"""`approvals settle` (AA-approvals-settle): after the person answered, in one step attest each
answered request from the harness transcript, record the verified answer as the operator's
prompt, and print one ready-to-send line per waiting agent.

It never approves or answers anything: the attest step reads the harness-written transcript
(`approvals.harness.attest`), and a request counts as settled only when its folded row says a
PERSON answered it (state answered, `human`). Anything else is refused and recorded nowhere."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..core.handlers.asks import ANSWERED, PENDING, QUESTION, asks_of, status
from ..core.model import fold
from ..services import sessions as S
from ..services.approvals import harness as H
from ._base import _load


def _answer(row: dict[str, Any]) -> str:
    """The person's answer as given: free text, else the chosen option or approved/denied."""
    return str(row.get("answer") or row.get("outcome") or "")


def _usable(row: dict[str, Any], cfg: Config) -> str:
    """How long the answer stays spendable: the row's own window, else `[approvals].use_ttl_s`."""
    ttl = int(row.get("use_ttl_s") or 0) or cfg.approvals.use_ttl_s
    if ttl <= 0:
        return "for as long as it is valid"
    return f"for {ttl // 3600} h" if ttl % 3600 == 0 else f"for {max(ttl // 60, 1)} min"


def _line(row: dict[str, Any], cfg: Config) -> str:
    """One ready-to-send line for the agent that filed ``row``."""
    spend = "spend it at once" if row["type"] != QUESTION else "act on it at once"
    return (
        f"to {row['requested_by']}: request {row['id']} answered by the operator: "
        f"{_answer(row)!r}; {spend}, usable {_usable(row, cfg)}."
    )


def _verified(row: dict[str, Any] | None, ask_id: str) -> str:
    """Why ``ask_id`` is not a settled person's answer, or an empty string when it is."""
    if row is None:
        return f"no ask {ask_id}"
    if row["state"] != ANSWERED:
        return f"{ask_id} is {status(row)}, not answered"
    if row.get("human") is not True:
        return f"{ask_id} was not answered by a person (answered_by {row['answered_by']!r})"
    return ""


def _classify(
    rows: dict[str, dict[str, Any]], wanted: list[str], fresh: set[str]
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, str]]]:
    """(settled rows, ids still waiting for an answer, refusals) after the attest step."""
    settled: list[dict[str, Any]] = []
    waiting: list[str] = []
    refused: list[dict[str, str]] = []
    for ask_id in wanted:
        row = rows.get(ask_id)
        if row is not None and row["state"] == PENDING and ask_id in fresh:
            waiting.append(ask_id)  # no answer in the transcript yet: not a failure
        elif why := _verified(row, ask_id):
            refused.append({"id": ask_id, "reason": why})
        elif row is not None:
            settled.append(row)
    return settled, waiting, refused


def _record(log, cfg, settled: list[dict[str, Any]], fresh: set[str], agent: str) -> list[str]:
    """Record each newly attested answer as the person's prompt, once. The check and the append
    run under the log's append lock, so two settles racing on one request record it once: the
    second sees the first's prompt. Returns the ids this call recorded."""
    mine = [r for r in settled if r["id"] in fresh]
    if not mine:
        return []
    done: list[str] = []
    with log.transaction():
        said = [str(e.data.get("text", "")) for e in log.read_all() if e.kind == "session.prompt"]
        sid, _how = S.resolve(log, "")
        for row in mine:
            if any(t.startswith(f"[{row['id']}] ") for t in said):
                continue
            S.prompt(
                log, cfg, sid, f"[{row['id']}] {_answer(row)}", relayed_by=agent or log.agent_id
            )
            done.append(row["id"])
    return done


def approvals_settle(repo: Path, ids: list[str] | None = None, *, agent: str = "") -> O.Outcome:
    """Attest ``ids`` (default: every pending request), record each person's answer, print lines."""
    log, cfg, _st = _load(repo, agent)
    if not cfg.approvals.accept_harness:
        return O.refused(
            "approvals.settle", "the harness channel is off ([approvals].accept_harness)"
        )
    state = fold(log.read_all(), strict=False)
    wanted = list(
        dict.fromkeys(ids or [i for i, r in asks_of(state).items() if status(r) == PENDING])
    )
    fresh = {i for i in wanted if (asks_of(state).get(i) or {}).get("state") == PENDING}
    for ask_id in wanted:
        if ask_id in fresh:
            H.attest(log, cfg, ask_id, repo=repo)  # the verdict is read back from the row below
    rows = asks_of(fold(log.read_all(), strict=False))
    settled, waiting, refused = _classify(rows, wanted, fresh)
    recorded = _record(log, cfg, settled, fresh, agent)
    lines = [_line(r, cfg) for r in sorted(settled, key=lambda r: (r["requested_by"], r["id"]))]
    data = {
        "id": [r["id"] for r in settled],
        "recorded": recorded,
        "waiting": waiting,
        "refused": refused,
        "messages": lines,
    }
    text = "\n".join(
        [*data["messages"], *(f"{i}: no answer yet" for i in waiting)]
        + [f"{r['id']}: {r['reason']}" for r in refused]
    )
    if refused:
        why = "; ".join(f"{r['id']}: {r['reason']}" for r in refused)
        return O.refused("approvals.settle", f"{len(settled)} settled; {why}", **data, text=text)
    if settled:
        return O.ok("approvals.settle", **data, text=text)
    return O.nothing(
        "approvals.settle",
        "no request has a person's answer yet: put `ddflow approvals ask <id>` to them first",
        **data,
    )
