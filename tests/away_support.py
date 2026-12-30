"""Shared helpers of the away-window tests: an operator's answer, as the chat channel records it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _templates import installed_project
from approvals_policy_support import WINDOW_PROOF, _chat, _state
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import clock
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import question as Q
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E
from ddflow.services.away import plan as PL
from ddflow.services.away import window as AW

SOFIA = "Europe/Sofia"
#: A holder that vanished long ago: what `claim_unavailable`, the rule these tests fire, is for.
GONE_LEASE = {"holder": "gone", "at": 0.0, "ttl_s": 1, "globs": ["t.py"]}
CHATS = "away-chats"
state_of = _state


def item_with_a_vanished_holder(repo):
    installed_project(repo)
    assert run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")[0] == 0
    EventLog(repo, "gone").append("lease.acquired", "T1", dict(GONE_LEASE))
    return repo


def away_cfg(**over: Any) -> Config:
    cfg = Config()
    cfg.away.enabled = True
    cfg.away.timezone = SOFIA
    for k, v in over.items():
        setattr(cfg.away, k, v)
    return cfg


def claim_canon() -> Canon:
    return Canon(verb="claim.force", agent="bot", item="T1", state="s")


def answer_open(repo, cfg, ask_id: str, *, choice: str = AW.OPEN_IT) -> None:
    """The person picks ``choice`` in chat, and it is attested."""
    log = EventLog(repo, "bot")
    row = E.get(_state(repo), ask_id)
    _chat(repo, row)
    person = A.Actor("harness:test", "operator", "credential", frozenset({"approve"}))
    E.answer(
        log, cfg, ask_id, choice, actor=person, digest=row["digest"], via=H.VIA, level=H.LEVEL,
        proof=WINDOW_PROOF,
    )  # fmt: skip


def say_in_chat(repo, ask_id: str, choice: str = AW.OPEN_IT) -> None:
    """The transcript the harness writes when the person picks ``choice`` in the agent's chat."""
    row = E.get(_state(repo), ask_id)
    text, use = Q.surfaced(row), f"toolu_{ask_id}"
    asked = {"type": "tool_use", "id": use, "name": H.TOOL,
             "input": {"questions": [{"question": text}]}}  # fmt: skip
    rows = [
        {"type": "assistant", "uuid": "A1", "message": {"content": [asked]}},
        {
            "type": "user", "uuid": "R1", "sourceToolAssistantUUID": "A1",
            "timestamp": clock.iso_at(clock.now_utc().timestamp()),
            "toolUseResult": {"answers": {text: choice}},
            "message": {"content": [{"type": "tool_result", "tool_use_id": use, "content": "x"}]},
            "permissionDecision": {"decision": "accept", "source": "user_temporary"},
        },
    ]  # fmt: skip
    chats = Path(repo) / ".ddflow" / "local" / CHATS
    chats.mkdir(parents=True, exist_ok=True)
    (chats / f"{ask_id}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def opened(repo, cfg, at, **plan: Any) -> str:
    """An agent asks for the window ``plan`` describes, the person opens it. The ask's id."""
    log = EventLog(repo, "bot")
    now = at[0].timestamp()
    ask = AW.ask(log, cfg, PL.build(cfg, now=now, **plan), now=now)
    answer_open(repo, cfg, ask.id)
    AW.open_with(log, cfg, ask.id)
    return ask.id
