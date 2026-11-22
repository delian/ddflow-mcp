"""An ask a person answered, on a repository's log: the operator's word a decision can cite
(`decision add --by operator --ask <id>`, B77e80b2991)."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.ask import engine as E


def answered_ask(repo: Path, monkeypatch, text: str = "yes") -> str:
    """Put a question and answer it as a person at a terminal; return its id."""
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
    log, cfg = EventLog(repo, "asker"), Config()
    ask = E.request(log, cfg, subject="decision", kind="question", text="decided?")
    E.answer(log, cfg, ask.id, E.ANSWERED_WORD, actor=A.resolve_actor(cfg, "me"), text=text)
    return ask.id
