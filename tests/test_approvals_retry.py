"""Bc97d045444: repeated manual `approvals request` must not deduplicate when `retry_armed` is on.

With `[approvals].auto_request = false`, a refusal files nothing and directs the agent to
`ddflow approvals request`. When `[approvals].auto_approve_after_retries > 0`, each manual
request of a retry verb must file a distinct pending ask so `refusals()` accumulates and the
retry threshold remains reachable.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli

from ddflow.api import approvals as API
from ddflow.api._base import _load_fresh
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import state as PS
from ddflow.services.approvals.canon import Canon


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _setup_failed_review(repo: Path, *, auto_approve_after_retries: int) -> None:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "t.py")
    run_cli(repo, "gate", "record", "T1", "critic", "--outcome", "failed", "--reason", "f")
    cfg_path = repo / ".ddflow" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text()
        + f"\n[approvals]\nauto_request = false\nauto_approve_after_retries = {auto_approve_after_retries}\n"
    )


def _canon(repo: Path) -> tuple[EventLog, object, Canon]:
    log, cfg, st = _load_fresh(repo, "bot")
    state_val = PS.PROVIDERS.get("gate.skip.failed_review")(st, "T1", "critic", {})
    canon = Canon(
        verb="gate.skip.failed_review",
        agent="bot",
        item="T1",
        target="critic",
        state=state_val,
    )
    return log, cfg, canon


def test_manual_approvals_request_reaches_retry_threshold_when_auto_request_is_false(repo):
    _setup_failed_review(repo, auto_approve_after_retries=2)
    log, cfg, canon = _canon(repo)
    first_refusal = C.operator_gate(log, cfg, canon)
    assert not first_refusal.ok and not first_refusal.ask_id
    assert "ddflow approvals request" in first_refusal.message

    o1 = API.approvals_request(
        repo, "gate.skip.failed_review", item="T1", target="critic", reason="retry 1", agent="bot"
    )
    assert o1.exit == 0 and o1.data["new"] is True

    o2 = API.approvals_request(
        repo, "gate.skip.failed_review", item="T1", target="critic", reason="retry 2", agent="bot"
    )
    assert o2.exit == 0
    assert o2.data["new"] is True
    assert o2.data["id"] != o1.data["id"]

    log, cfg, canon = _canon(repo)
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["via"] == "policy" and got.stamp["policy"] == "auto-after-retries"
    st = fold(log.read_all(), strict=False)
    assert asks_of(st)[got.ask_id]["notify"] == 2


def test_manual_approvals_request_still_deduplicates_when_retry_threshold_is_zero(repo):
    _setup_failed_review(repo, auto_approve_after_retries=0)
    o1 = API.approvals_request(
        repo, "gate.skip.failed_review", item="T1", target="critic", reason="retry 1", agent="bot"
    )
    o2 = API.approvals_request(
        repo, "gate.skip.failed_review", item="T1", target="critic", reason="retry 2", agent="bot"
    )
    assert o1.exit == 0 and o1.data["new"] is True
    assert o2.exit == 0 and o2.data["new"] is False and o2.data["id"] == o1.data["id"]
