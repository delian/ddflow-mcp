"""The standing window of the approval rules (`policy`): when the operator opened it and until when it
stands. Import `policy`, not this file."""

from __future__ import annotations

import math
from typing import Any

from ...config import Config
from ...core import clock
from ...core.handlers.asks import ANSWERED, APPROVAL, APPROVED, asks_of
from . import question as Q
from ._policy_rules import RULES
from .canon import Canon

#: The channel of a chat answer as `via` records it (`harness.VIA`; that module imports this one).
CHAT = "harness"


def _as_of(row: dict[str, Any], at: float) -> dict[str, Any]:
    """``row`` as it stood ``at``: a revocation that came later had not happened yet, and what the
    window gave until then stays given."""
    if clock.epoch(row.get("revoked_at") or "", default=0.0) <= at:
        return row
    return {**row, "state": ANSWERED, "revoked_at": "", "revoked_by": ""}


def _revoked_choice(row: dict[str, Any]) -> bool:
    """A window choice taken back. No proof is asked: it can only close."""
    return bool(row["opened_window"] and row.get("revoked_at"))


def _says_window(row: dict[str, Any]) -> bool:
    """Whether ``row`` says that the operator chose the standing window: an approval that stands,
    given in chat. Only that channel offers the choice and proves it (`harness.verify` compares
    the option itself); a terminal's or a signed answer proves its outcome, not this claim."""
    return (
        bool(row["opened_window"] and row["answered_at"])
        and (row["type"], row["state"], row["outcome"]) == (APPROVAL, ANSWERED, APPROVED)
        and row["via"] == CHAT
    )


def window_start(state, cfg: Config, *, at: float = math.inf) -> float:
    """When the operator last opened the standing window (by ``at``): the epoch of the newest answer that
    picked the standing-window choice, 0.0 when there is none. Only that proven choice opens it
    (operator, Q2bc417a97d): an automatic approval neither opens nor extends it, so the window ends
    `[approvals].standing_window_s` after the choice however much it is used (Be779453216), and a
    record of an automatic approval, which carries no proof, is worth nothing here
    (B74e98af992), nor is a claimed choice whose proof does not hold (B490cd320a8). Which verbs the open window covers is `[approvals].standing_verbs`,
    whatever verb the choice was made on. Revoking the newest choice closes the window: an earlier
    choice does not come back into force.
    The fold keeps every ask row for the life of the log, so the start outlives the answer's TTL."""
    chosen = [
        (clock.epoch(r["answered_at"], default=0.0), r)
        for r in (_as_of(row, at) for row in asks_of(state).values())
        if _says_window(r) or _revoked_choice(r)
    ]
    # newest first, so only the choices that could count have their proof read
    newest = sorted((c for c in chosen if c[0] <= at), key=lambda c: c[0], reverse=True)
    for when, row in newest:
        if _revoked_choice(row):
            return 0.0
        if not Q.unproven(row, cfg):
            return when
    return 0.0


def window_until(state, cfg: Config) -> float:
    """When the window the operator last opened ends, 0.0 when none was ever opened."""
    start = window_start(state, cfg)
    return start + cfg.approvals.standing_window_s if start > 0.0 else 0.0


def window_line(state, cfg: Config, now: float) -> str:
    """The open window in one line for doctor, `approvals log` and the brief: when it ends and how
    many automatic approvals it gave; "" when it is closed or no rule is switched on."""
    until = window_until(state, cfg)
    if not cfg.approvals.policy or now >= until:
        return ""
    since = until - cfg.approvals.standing_window_s
    # the rules that need the window: neither the retry rule nor ddflow's own acceptances
    windowed = {f"policy:{rule}" for rule in RULES}
    given = sum(
        1
        for r in asks_of(state).values()
        if r["policy"]
        and r["answered_by"] in windowed
        and clock.epoch(r["answered_at"], default=0.0) >= since
    )
    return (
        f"standing approval window: open until {clock.iso_at(until, timespec='seconds')}, "
        f"{given} automatic approval(s) since the operator opened it"
    )


def _window_open(canon: Canon, state, cfg: Config, now: float) -> bool:
    """Is the standing window open now, for ``canon``'s verb? The verb must be inside
    `[approvals].standing_verbs` and the operator must have opened the window less than
    `[approvals].standing_window_s` seconds ago."""
    return canon.verb in cfg.approvals.standing_verbs and now < window_until(state, cfg)
