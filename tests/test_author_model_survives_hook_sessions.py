"""A declared author model survives later sessions that declare none (B14b9e58413).

Hooks open a session with model "" on every call, so minutes after `session start --model X`
the author resolved to "" again: no reviewer ordering, no tier, no round stop.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ddflow.api.lifecycle.author import _author_model
from ddflow.api.review.run_reviewers import _order_cross_family_first
from ddflow.api.review.tier import _author, _tier_evidence, prefer_independent
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services import sessions as S
from ddflow.services.review.model import REVIEWED
from ddflow.services.swarm import models as SM

AUTHOR = "moonshotai/Kimi-K3.1-Pro"
OTHER = "deepseek-ai/DeepSeek-V4.1-Flash"


def _cfg() -> Config:
    cfg = Config()
    cfg.agent.family = ""
    return cfg


def _hook_session(log, cfg, sid: str = "h-ses_later") -> None:
    """What a hook records: the lifecycle hooks, and the prompt hook (harness name as tool)."""
    log.append("session.started", sid, {"tool": "hook", "cwd": "."})
    S.capture_prompt(log, cfg, sid + "-prompt", "carry on", tool="kilo")


def _declared_then_hooked(repo, *models: str):
    cfg = _cfg()
    log = EventLog(repo, "lane")
    for model in models:
        S.start(log, cfg, model=model, agent_tool="kilo")
    _hook_session(log, cfg)
    return cfg, log, fold(log.read_all(), strict=False)


def test_a_hook_session_does_not_hide_the_declared_model(repo):
    cfg, _log, st = _declared_then_hooked(repo, AUTHOR)
    assert L.open_session_model(st, "lane") == AUTHOR
    assert _author_model(st, "lane", "", cfg) == (AUTHOR, "session")
    assert _author(st, cfg, "lane") == AUTHOR


def test_the_newest_declaration_wins(repo):
    _, _log, st = _declared_then_hooked(repo, OTHER, AUTHOR)
    assert L.open_session_model(st, "lane") == AUTHOR


def test_an_imported_session_declares_nothing(repo):
    cfg = _cfg()
    log = EventLog(repo, "lane")
    S.start(log, cfg, model=AUTHOR)
    log.append("session.started", "imported-1", {"model": "(imported)", "tool": "ddflow import"})
    assert L.open_session_model(fold(log.read_all(), strict=False), "lane") == AUTHOR


def test_review_order_picker_and_tier_still_see_the_author_after_a_hook(repo):
    cfg, _log, st = _declared_then_hooked(repo, AUTHOR)
    own = SimpleNamespace(
        name="own", model="Kimi-K3.1-Pro", family="moonshot", priority=1,
        resolved_family=lambda: "moonshot", status=REVIEWED,
    )  # fmt: skip
    other = SimpleNamespace(
        name="other", model=OTHER, family="deepseek", priority=9,
        resolved_family=lambda: "deepseek", status=REVIEWED,
    )  # fmt: skip
    author, _source = _author_model(st, "lane", "", cfg)
    assert _order_cross_family_first([own, other], author, cfg, lambda _: None) == [other, own]
    assert prefer_independent(st, cfg, "lane", [own, other]) == [other]
    assert _tier_evidence(st, cfg, "lane", own) == {"independence_tier": "none"}


@pytest.mark.parametrize("family, expected", [("deepseek", "deepseek"), ("moonshot", AUTHOR)])
def test_a_configured_family_wins_over_a_session_model_it_contradicts(repo, family, expected):
    """The surviving declaration may be old: `[agent].family` is what says who writes now."""
    cfg, _log, st = _declared_then_hooked(repo, AUTHOR)
    cfg.agent.family = family
    assert _author(st, cfg, "lane") == expected


@pytest.mark.parametrize(
    "sid, data",
    [
        ("h-ses_1", {"tool": "hook"}),
        ("h-ses_2", {"tool": "kilo", "model": ""}),
        ("s2", {"tool": "kilo", "model": "", "implicit": True}),
        ("s1", {"tool": "kilo", "model": "", "resumed": True}),
        ("s3", {"tool": "", "model": "", "mailbox": {"instance": "x"}}),
    ],
)
def test_no_automatic_session_hides_the_model_from_the_gates_or_the_ledger(repo, sid, data):
    log = EventLog(repo, "lane")
    S.start(log, _cfg(), model=AUTHOR, session_id="s1")
    log.append("session.started", sid, data)
    events = log.read_all()
    assert L.open_session_model(fold(events, strict=False), "lane") == AUTHOR
    assert SM._models(events)["lane"][-1][1] == AUTHOR


def test_a_session_started_by_hand_without_a_model_still_makes_the_author_unknown(repo):
    """The other side of the rule (D: the latest declaration speaks, even an empty one)."""
    cfg = _cfg()
    log = EventLog(repo, "lane")
    S.start(log, cfg, model=AUTHOR)
    S.start(log, cfg, agent_tool="kilo")
    events = log.read_all()
    assert L.open_session_model(fold(events, strict=False), "lane") == ""
    assert SM._models(events)["lane"][-1][1] == ""
