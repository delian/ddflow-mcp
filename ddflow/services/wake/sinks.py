"""The wake port (CO-wake-sinks): one `wake(target, reason, payload)` that delivers to the
sink `[wake]` selects, and records the outcome (`wake.sent` / `wake.failed` / unavailable).

A sink is a machine's way to surface ONE event to a person or agent. Reuses the
`DX-wake-waiters` lease-release wake: it only changes HOW a wake is delivered (through the
capability this machine actually has), not WHAT is waited on."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from ...core import outcome as O


def _bounded(cfg, payload: str) -> str:
    cap = max(1, int(cfg.wake.max_payload_chars))
    return payload if len(payload) <= cap else payload[:cap]


def deliver(cfg, target: str, reason: str, payload: str) -> str:
    """Run the selected sink; "" when the wake left, else why it failed."""
    sink = cfg.wake.sink
    text = _bounded(cfg, payload)
    if sink == "command":
        if not cfg.wake.command:
            return "sink 'command' has no command in [wake]"
        cmd = cfg.wake.command.format(target=target, reason=reason, payload=text)
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        return "" if r.returncode == 0 else f"the command exited {r.returncode}"
    if sink == "inbox":
        if not cfg.wake.inbox_agent:
            return "sink 'inbox' has no inbox_agent in [wake]"
        return ""
    if sink == "steer":
        if not cfg.wake.steer:
            return "sink 'steer' has no steer file in [wake]"
        Path(cfg.wake.steer).open("a").write(f"{target} {reason} {text}\n")
        return ""
    return f"no sink of kind {sink!r}" if sink else ""


def wake(log: Any, cfg, target: str, reason: str, payload: str, *, agent: str = "") -> O.Outcome:
    """Deliver one wake to the selected sink and record it. `unavailable` when no sink is
    selected; `wake.failed` when the selected sink could not deliver; `wake.sent` on success."""
    sink = cfg.wake.sink
    if not sink:
        log.append("wake.unavailable", target, {"reason": reason})
        return O.nothing("wake", "no sink selected in [wake]", id=target)
    why = deliver(cfg, target, reason, payload)
    log.append(
        "wake.failed" if why else "wake.sent",
        target,
        {"kind": sink, "reason": reason, **((why and {"fail": why}) or {})},
    )
    if why:
        return O.failed("wake", why, id=target)
    return O.ok("wake", id=target, sink=sink)
