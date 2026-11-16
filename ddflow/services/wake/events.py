"""Subscription wakes (CO-wake-events): who is woken for which ddflow event, fired through
CO-wake-sinks from the event at write time, deduplicated per event id."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import sinks


def trigger_for(kind: str) -> str:
    """The subscription key an event kind maps to ("" when it trues nobody): a gate outcome
    is `gate_end`, a lease change `lease_released`, an approval ask `approval`, a red main
    `main_red`, a finished suite `suite_finished`."""
    if kind.startswith("gate."):
        return "gate_end"
    if kind == "lease.released":
        return "lease_released"
    if kind.startswith("approval."):
        return "approval"
    if kind in ("ci.failed", "integration_tests.failed"):
        return "main_red"
    if kind in ("integration_tests.finished", "suite.finished"):
        return "suite_finished"
    return ""


def fire_on_event(cfg, log: Any, repo: Path, kind: str, subject: str) -> list[str]:
    """Wake every subscriber to ``kind``'s trigger, once per event. Returns the woken agents."""
    key = trigger_for(kind)
    if not key:
        return []
    event = f"{kind} {subject}"
    reason = f"{key} {event}"
    woke: list[str] = []
    for agent, events in (cfg.wake.subscriptions or {}).items():
        if key in (events or []) and not _already_woke(log, agent, reason):
            sinks.wake(log, cfg, repo, agent, reason, event)
            woke.append(agent)
    return woke


def _already_woke(log: Any, agent: str, reason: str) -> bool:
    """Whether this run already woke ``agent`` for this event (the fired-at-write-time dedup)."""
    return any(
        e.kind == "wake.sent"
        and e.subject == agent
        and (e.data or {}).get("reason") == reason
        for e in log.read_all()
    )
