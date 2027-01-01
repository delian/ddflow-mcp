"""`approvals settle` (AA-approvals-settle): after the person answered, in one step attest each
answered request from the harness transcript, record the verified answer as the operator's
prompt, print one ready-to-send line per waiting agent, say what became of a chosen standing
window, and wake the askers (`ask_wake.ring`, as `attest` does).

It never approves or answers anything: the attest step reads the harness-written transcript
(`approvals.harness.attest`), and a request counts as settled only when its folded row says a
PERSON answered it (state answered, `human`) and the channel it names still proves it
(`question.unproven`). Anything else is refused and recorded nowhere.

Ports and adapters: no new port. It composes the harness attest path (transcript read through its
existing adapter), the session-prompt service and the read-only ask fold; the api layer opens no
file, process or network itself and never imports the ask engine."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import clock
from ..core import outcome as O
from ..core.handlers.asks import (
    ANSWERED,
    APPROVED,
    PENDING,
    QUESTION,
    SUPERSEDED,
    asks_of,
    same_command_request,
    status,
)
from ..core.model import fold
from ..services import sessions as S
from ..services.approvals import harness as H
from ..services.approvals import question as Q
from ..services.approvals import window_choice as WC
from ._base import _load
from .ask_wake import ring

Row = dict[str, Any]


def _answer(row: Row) -> str:
    """The person's answer as given: free text, else the chosen option or approved/denied."""
    return str(row.get("answer") or row.get("outcome") or "")


def _chosen(row: Row) -> str:
    """The answer as the person's prompt records it: the option they picked."""
    return H.window_label(row["id"]) if row.get("opened_window") else _answer(row)


def _left(row: Row) -> float | None:
    """Seconds the answered approval can still be spent, as `consume` counts them (the window
    recorded on the request; none recorded means no expiry): None when it never expires."""
    ttl = int(row.get("use_ttl_s") or 0)
    if ttl <= 0:
        return None
    return clock.epoch(row["answered_at"], default=0.0) + ttl - clock.now_utc().timestamp()


def _usable(row: Row) -> str:
    left = _left(row)
    if left is None:
        return "with no expiry"
    mins = max(math.ceil(left / 60), 1)
    return f"for {mins // 60} h" if mins % 60 == 0 else f"for {mins} min"


def _stale(row: Row) -> bool:
    """Whether the answered approval's spend window has passed."""
    left = _left(row)
    return left is not None and left < 0  # `consume` refuses only past the window


def _line(row: Row) -> str:
    """One ready-to-send line for the agent that filed ``row``: what it may do now."""
    who, ask_id, said = row["requested_by"], row["id"], _answer(row)
    if row["type"] == QUESTION:
        mark = f" ({Q.OWN_WORDS})" if Q.own_words(row) else ""
        return f"to {who}: question {ask_id} answered by the operator{mark}: {said!r}; act on it at once."
    if row["outcome"] != "approved":
        return f"to {who}: request {ask_id} was {said!r} by the operator; do not run the command."
    if row["uses"] > 0 and row["used"] >= row["uses"]:
        return f"to {who}: request {ask_id} is approved but already spent; file a new request."
    if _stale(row):
        return f"to {who}: request {ask_id} is approved but its window has passed; file a new one."
    return (
        f"to {who}: request {ask_id} answered by the operator: {said!r}; spend it at once, "
        f"usable {_usable(row)}."
    )


def _spendable(row: Row) -> bool:
    """Whether an answered approval can still be spent: approved, uses left, window open."""
    spent = row["uses"] > 0 and row["used"] >= row["uses"]
    return row["outcome"] == "approved" and not spent and not _stale(row)


def _closed_line(row: Row, winner: Row) -> str:
    if _spendable(winner):
        return (
            f"to {row['requested_by']}: request {row['id']} is closed: the equivalent request "
            f"{winner['id']} was approved by the operator; use that one."
        )
    return (
        f"to {row['requested_by']}: request {row['id']} is closed by the equivalent request "
        f"{winner['id']}, which can no longer be spent; file a new request."
    )


def _verified(row: Row | None, ask_id: str, cfg: Config) -> str:
    """Why ``ask_id`` is not a settled person's answer, or an empty string when it is."""
    if row is None:
        return f"no ask {ask_id}"
    if row["state"] != ANSWERED:
        return f"{ask_id} is {status(row)}, not answered"
    if row.get("human") is not True:
        return f"{ask_id} was not answered by a person (answered_by {row['answered_by']!r})"
    return Q.unproven(row, cfg)


def _closes(winner: Row, row: Row, cfg: Config) -> bool:
    """Whether ``winner`` is what closes ``row``: a proven approval of the same command."""
    same = winner["outcome"] == APPROVED and same_command_request(row, winner)
    return same and not _verified(winner, winner["id"], cfg)


def _classify(
    rows: dict[str, Row], wanted: list[str], verdicts: dict[str, str], cfg: Config
) -> tuple[list[Row], list[Row], list[str], list[dict[str, str]]]:
    """(settled rows, rows closed by a settled winner, ids still waiting, refusals), after the
    attest step. ``verdicts`` holds what `attest` said for each request it was asked about."""
    settled: list[Row] = []
    closed: list[Row] = []
    waiting: list[str] = []
    refused: list[dict[str, str]] = []
    for ask_id in wanted:
        row = rows.get(ask_id)
        said = verdicts.get(ask_id)
        if row is not None and status(row) == PENDING and said is not None:
            if said.startswith(H.WAITING):
                waiting.append(ask_id)  # no answer in the transcript yet: not a failure
            else:
                refused.append({"id": ask_id, "reason": said})  # attest's own refusal
        elif row is not None and row["state"] == SUPERSEDED:
            winner = rows.get(str(row.get("superseded_by")))
            if winner is not None and _closes(winner, row, cfg):
                closed.append(row)  # an equivalent request won: a closure, not a failure
            else:
                refused.append({"id": ask_id, "reason": _verified(row, ask_id, cfg)})
        elif why := _verified(row, ask_id, cfg):
            refused.append({"id": ask_id, "reason": why})
        elif row is not None:
            settled.append(row)
    return settled, closed, waiting, refused


def _record(log, cfg, settled: list[Row], agent: str) -> list[str]:
    """Record each settled answer as the person's prompt, once (also one attested earlier by
    another route and never recorded). The check and the append
    run under the log's append lock, so two settles racing on one request record it once: the
    second sees the first's prompt. Returns the ids this call recorded; none when prompt
    logging is off (`[session].log_prompts`), which also opens no session."""
    mine = settled
    if not mine or not cfg.session.log_prompts:
        return []
    done: list[str] = []
    with log.transaction():
        said = [str(e.data.get("text", "")) for e in log.read_all() if e.kind == "session.prompt"]
        sid, _how = S.resolve(log, "")
        for row in mine:
            if any(t.startswith(f"[{row['id']}] ") for t in said):
                continue
            S.prompt(
                log, cfg, sid, f"[{row['id']}] {_chosen(row)}", relayed_by=agent or log.agent_id
            )
            done.append(row["id"])
    return done


def _attest(log, cfg, repo: Path, wanted: list[str], rows: dict[str, Row]) -> dict[str, str]:
    """Ask `attest` about every still-pending request; its verdict per request id."""
    verdicts: dict[str, str] = {}
    for ask_id in wanted:
        row = rows.get(ask_id)
        if row is not None and status(row) == PENDING:
            verdicts[ask_id] = H.attest(log, cfg, ask_id, repo=repo)[1]
    return verdicts


def _windows(log, repo: Path, settled: list[Row], verdicts: dict[str, str]) -> dict[str, str]:
    """What became of the standing window, per settled answer that chose it: what `attest` just
    said of writing it, and whether it is open now, as the whole config has it (read again)."""
    chosen = [r for r in settled if r.get("opened_window")]
    if not chosen:
        return {}
    state, cfg = fold(log.read_all(), strict=False), Config.load(repo)
    is_open, now = WC.window_now(state, cfg, clock.now_utc().timestamp())
    out: dict[str, str] = {}
    for r in chosen:
        wrote = WC.window_part(verdicts.get(r["id"], ""))
        if wrote.startswith(WC.ENABLED) and not is_open:
            out[r["id"]] = f"{wrote}, but it is not open now: another config layer overrides it"
        else:  # another layer may make it shorter or longer, or an earlier window may still run
            out[r["id"]] = f"{wrote}; {now}" if wrote else now
    return out


def approvals_settle(repo: Path, ids: list[str] | None = None, *, agent: str = "") -> O.Outcome:
    """Attest ``ids`` (default: every pending request), record each person's answer, print lines."""
    log, cfg, _st = _load(repo, agent)
    if not cfg.approvals.accept_harness:
        return O.refused(
            "approvals.settle", "the harness channel is off ([approvals].accept_harness)"
        )
    before = asks_of(fold(log.read_all(), strict=False))
    wanted = list(dict.fromkeys(ids or [i for i, r in before.items() if status(r) == PENDING]))
    verdicts = _attest(log, cfg, repo, wanted, before)
    rows = asks_of(fold(log.read_all(), strict=False))
    settled, closed, waiting, refused = _classify(rows, wanted, verdicts, cfg)
    recorded = _record(log, cfg, settled, agent)
    lines = [_line(r) for r in sorted(settled, key=lambda r: (r["requested_by"], r["id"]))]
    lines += [_closed_line(r, rows[str(r["superseded_by"])]) for r in closed]
    window = _windows(log, repo, settled, verdicts)
    woken = ring(repo) if settled or closed else []
    data = {
        "id": [r["id"] for r in settled],
        "recorded": recorded,
        "recording": "on" if cfg.session.log_prompts else "off ([session].log_prompts)",
        "waiting": waiting,
        "refused": refused,
        "messages": lines,
        "window": window,
    }
    note = (
        []
        if cfg.session.log_prompts
        else ["answers are not recorded: [session].log_prompts is off"]
    )
    text = "\n".join(
        [*lines, *(f"{i}: {part}" for i, part in window.items()), *woken, *note]
        + [f"{i}: no answer yet" for i in waiting]
        + [f"{r['id']}: {r['reason']}" for r in refused]
    )
    if refused:
        why = "; ".join(f"{r['id']}: {r['reason']}" for r in refused)
        return O.refused("approvals.settle", f"{len(settled)} settled; {why}", **data, text=text)
    if settled or closed:
        return O.ok("approvals.settle", **data, text=text)
    return O.nothing(
        "approvals.settle",
        "no request has a person's answer yet: put `ddflow approvals ask <id>` to them first",
        **data,
    )
