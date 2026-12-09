"""A lane's launch directive: the prompt a coordinator gave it, kept in the log (RS-lane-directive-record).

A harness subagent never passes through ddflow, so after a restart that lost the coordinator's
scratch files nothing said what the lane had been told to do. `record` writes that prompt as a
`session.note` of source ``directive`` (the kind `handoff_pack` already reads: no new event
kind) flagged ``launch``, with the lane, item, the lease it was given under, the harness agent
id and the brief's path. `latest` folds the newest launch directive per lane back out for the
RESUME section. The agent id and brief path are cut at ``[handoff_pack] note_chars``. Free text only ever leaves here redacted and cut at
``[handoff_pack] max_directive_bytes`` (bytes, on a character boundary), with a marker that
says it was cut (r-bounded-everything).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ..config import Config
from ..core import provenance as PV
from ..core.events import Event
from .sessions import redact

#: The `session.note` source that marks a lead's message to a lane as a directive.
DIRECTIVE = "directive"
TARGET = re.compile(r"^\[to ([^\]\n]{1,80})\]\s*")


def target_text(lane: str, text: str) -> str:
    """The note text a directive carries: its target first, so the pack can name it."""
    return f"[to {PV.clean(lane)}] {text}"


def clip(cfg: Config, text: str) -> tuple[str, bool]:
    """``text`` redacted (fails closed: a placeholder, never the raw text), then cut at
    ``max_directive_bytes`` with a visible marker. Returns (text, whether it was cut)."""
    clean, _n = redact(text, cfg)
    cap = max(0, int(cfg.handoff_pack.max_directive_bytes))
    raw = clean.encode("utf-8")
    if len(raw) <= cap:
        return clean, False
    kept = raw[:cap].decode("utf-8", errors="ignore")
    gone = len(raw) - len(kept.encode("utf-8"))
    return (
        f"{kept}\n[cut: {gone} more bytes not kept; [handoff_pack] max_directive_bytes {cap}]",
        True,
    )


def _line(cfg: Config, value: str) -> str:
    clean, _n = redact(str(value or ""), cfg)
    return PV.clean(clean, cap=max(0, int(cfg.handoff_pack.note_chars)))


def record(
    log: Any,
    cfg: Config,
    session_id: str,
    lane: str,
    text: str,
    *,
    item: str = "",
    lease: str = "",
    agent_id: str = "",
    brief: str = "",
) -> dict[str, Any]:
    """Write ``lane``'s launch directive into the log; returns the event data it wrote."""
    body, cut = clip(cfg, text)
    data: dict[str, Any] = {
        "text": target_text(lane, body),
        "item": item,
        "source": DIRECTIVE,
        "launch": True,
        "lease": lease,
        "agent_id": _line(cfg, agent_id),
        "brief": _line(cfg, brief),
        "cut": cut,
    }
    log.append("session.note", session_id, data)
    return data


def latest(events: Sequence[Event], cfg: Config) -> dict[str, dict[str, Any]]:
    """The newest launch directive per lane: ``lane -> {at, by, item, text, agent_id, brief,
    cut, id}``. ``text`` is bare (redacted and cut again at the CURRENT cap, as a lowered knob
    must bind older records too); the reader fences it."""
    out: dict[str, dict[str, Any]] = {}
    for e in sorted(events, key=lambda x: (x.ts, x.id)):
        if e.kind != "session.note" or e.data.get("source") != DIRECTIVE:
            continue
        if not e.data.get("launch"):
            continue
        raw = str(e.data.get("text") or "")
        m = TARGET.match(raw)
        if not m:
            continue
        body, cut = clip(cfg, raw[m.end() :])
        out[PV.clean(m.group(1))] = {
            "at": e.ts,
            "by": PV.clean(e.agent),
            "item": PV.clean(str(e.data.get("item") or "")),
            "text": body,
            "agent_id": PV.clean(str(e.data.get("agent_id") or "")),
            "brief": PV.clean(
                str(e.data.get("brief") or ""),
                cap=max(0, int(cfg.handoff_pack.note_chars)),
            ),
            "cut": cut or bool(e.data.get("cut")),
            "id": e.id,
        }
    return out
