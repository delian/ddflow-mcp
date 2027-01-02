"""The session start for an agent that has no hook to deliver it: the first tool call of an
MCP connection carries a compact preamble once.

Not every agent shows MCP initialize instructions or runs a session hook. The first call of
a new connection, whatever it is, gets the start of a session appended as a second content
block (``content[0]`` stays the answer): open session or recovery, the top of the brief,
missing companions. It is skipped when a native hook already delivers the same text for the
agent's harness, when the call is the brief itself, and when ``[session].first_call`` is off.
The session it opens is recorded with the harness name, so the start is attributed.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import Config
from ..infra.log import EventLog, bounded_wait
from ..services import harnessreg as HR
from ..services import hookwriters as HW
from ..services import sessions as S
from ..services.clientharness import harness_of
from .setup import _session_start

#: Tools that already carry the start of a session in their own answer.
CARRIES_START = frozenset({"ddflow_brief"})


def hook_delivers(repo: Path, harness: str) -> bool:
    """Is a native hook that injects the session start installed for ``harness``?"""
    h = HR.get(harness)
    if h is None or h.hooks is None or "session_start" not in h.hooks.inject:
        return False
    event = h.hooks.events.get("session_start")
    return any(on is True and spec.event == event for spec, on, _why in HW.state(repo, h))


def clip(text: str, max_tokens: int) -> str:
    limit = max(1, max_tokens) * 4  # about four characters a token: a ceiling, not a measure
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n...(clipped; call ddflow_brief for the rest)"


def preamble(repo: Path, agent: str, tool: str, client_info: Mapping[str, Any]) -> str | None:
    """The text to append to the first call's reply, "" when none is due, or None when it
    could not be built (the caller tries again on a later call). Never raises: a failing
    preamble must not fail the call it rides on."""
    try:
        cfg = Config.load(repo)
        if not cfg.session.first_call or tool in CARRIES_START:
            return ""
        harness = harness_of(client_info)
        if not harness and not client_info:
            return ""  # a connection that never said who it is (no initialize) gets no start
        # An agent that could not be told apart from its family is covered if ANY native
        # session hook of this project delivers the start: a duplicate costs more than a gap.
        if (
            hook_delivers(repo, harness)
            if harness
            else any(hook_delivers(repo, h.id) for h in HR.load())
        ):
            return ""
        # It rides on an answer that is ready: a held events lock is not worth the log's whole
        # wait. Busy ends in the except below, and the next call of the connection tries again.
        with bounded_wait(cfg.mcp.busy_after_s):
            S.resolve(
                EventLog(repo, agent, log_cfg=cfg.log), tool=harness
            )  # records the start with the harness name
            body = _session_start(repo, agent).data.get("message", "")
        return clip(body, cfg.session.first_call_max_tokens) if body else ""
    except Exception:
        return None
