"""The subscription wake (CO-wake-events): a gate end / approval / main-red / lease-released /
suite-finished event wakes its subscriber through the wake port, once per event."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services.wake import events as WE


def _cfg(subs: dict) -> Config:
    cfg = Config.load()
    cfg.wake.sink = "command"
    cfg.wake.command = "exit 0"
    cfg.wake.subscriptions = subs
    return cfg


def _sent(log: EventLog, agent: str):
    return [e for e in log.read_all() if e.kind == "wake.sent" and e.subject == agent]


def test_a_gate_end_wakes_its_subscriber_once(repo):
    log = EventLog(repo, "alice")
    cfg = _cfg({"alice": ["gate_end"]})
    woke = WE.fire_on_event(cfg, log, repo, "gate.failed", "T1")
    assert woke == ["alice"], woke
    assert _sent(log, "alice"), "no wake sent"
    # the same event, fired again (replay), wakes no one a second time
    again = WE.fire_on_event(cfg, log, repo, "gate.failed", "T1")
    assert again == [], again
    assert len(_sent(log, "alice")) == 1


def test_a_red_main_wakes_the_coordinator(repo):
    log = EventLog(repo, "alice")
    cfg = _cfg({"coordinator": ["main_red"]})
    woke = WE.fire_on_event(cfg, log, repo, "ci.failed", "head")
    assert woke == ["coordinator"], woke
    assert _sent(log, "coordinator"), "no wake to coordinator"


def test_an_unsubscribed_event_wakes_no_one(repo):
    log = EventLog(repo, "alice")
    cfg = _cfg({"coordinator": ["main_red"]})
    assert WE.fire_on_event(cfg, log, repo, "gate.failed", "T1") == []
    assert not _sent(log, "alice")
