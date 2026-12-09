"""Who may loosen a listed config check (bug Bf45bcfe605,
D-config-guard-operator-loosens-2026-12-01): the operator from their own unmarked shell, or an
agent spending an approval the operator answered for that change. Every other writer is refused."""

from __future__ import annotations

import re
import time
import tomllib

import pytest
from conftest import run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.surfaces import mcp

OK, REFUSED = 0, 3
KEY = "gates.task_pipeline"
LOOSE = "implement,merge"  # drops unit_tests from the shipped pipeline


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    return repo


def _pipeline(repo):
    data = tomllib.loads((repo / ".ddflow" / "config.toml").read_text())
    return data.get("gates", {}).get("task_pipeline")


def _asks(repo):
    return asks_of(fold(EventLog(repo, "probe").read_all(), strict=False))


def _spend(repo, approval, *, key=KEY, value=LOOSE, agent="bot"):
    return run_cli(repo, "config", "--set", key, value, "--approval", approval, agent=agent)


def _request(repo, agent="bot"):
    code, _o, err = _spend(repo, "request", agent=agent)
    assert code == REFUSED, err
    return re.search(r"approval (Q[0-9a-f]+)", err)[1]


def _answer(repo, ask_id):
    digest = _asks(repo)[ask_id]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == OK, err


def test_the_operators_own_shell_may_loosen(proj):
    code, out, err = run_cli(proj, "config", "--set", KEY, LOOSE)
    assert code == OK, out + err
    code, out, err = run_cli(proj, "workflow", "drop", "implement")
    assert code == OK, out + err


@pytest.mark.parametrize(
    "argv",
    [("config", "--set", KEY, LOOSE), ("workflow", "drop", "unit_tests")],
    ids=["config", "workflow"],
)
def test_an_agent_without_an_approval_is_refused(proj, argv):
    code, _o, err = run_cli(proj, *argv, agent="bot")
    assert code == REFUSED and "needs the operator" in err, err
    assert _pipeline(proj) is None


def test_an_mcp_call_is_refused_without_any_agent_name(proj):
    reply = mcp.Server(proj, called_from=proj).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_configure", "arguments": {"set": KEY, "value": LOOSE}},
        }
    )
    assert reply["result"]["_meta"]["exit"] == REFUSED, reply
    assert _pipeline(proj) is None


def test_an_mcp_agent_can_request_and_spend_a_config_approval(proj):
    """B949092ce11: MCP-only agents have the same approval route as CLI agents."""

    def spend(approval):
        return mcp.Server(proj, agent="bot", called_from=proj).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ddflow_configure",
                    "arguments": {"set": KEY, "value": LOOSE, "approval": approval},
                },
            }
        )

    reply = spend("request")
    assert "result" in reply, reply
    assert reply["result"]["_meta"]["exit"] == REFUSED, reply
    ask_id = re.search(r"approval (Q[0-9a-f]+)", str(reply))[1]
    assert _pipeline(proj) is None

    _answer(proj, ask_id)
    reply = spend(ask_id)
    assert reply["result"]["_meta"]["exit"] == OK, reply
    assert _pipeline(proj) == LOOSE


def test_an_agent_spending_the_operators_answer_may_loosen_once(proj):
    ask_id = _request(proj)
    code, _o, err = _spend(proj, ask_id)
    assert code == REFUSED and "not answered" in err, err
    assert _pipeline(proj) is None
    _answer(proj, ask_id)
    code, out, err = _spend(proj, ask_id)
    assert code == OK, out + err
    assert _pipeline(proj) == LOOSE  # `--set` writes the comma list as typed
    code, _o, err = _spend(proj, ask_id)
    assert code == REFUSED and "spent" in err, err


def test_an_answer_for_another_change_is_refused(proj):
    ask_id = _request(proj)
    _answer(proj, ask_id)
    code, _o, err = _spend(proj, ask_id, value="merge")
    assert code == REFUSED and "other state" in err, err
    code, _o, err = _spend(proj, ask_id, key="gates.required", value="merge")
    assert code == REFUSED, err
    assert _pipeline(proj) is None


def test_another_agents_answered_approval_is_refused(proj):
    ask_id = _request(proj, agent="bot")
    _answer(proj, ask_id)
    code, _o, err = _spend(proj, ask_id, agent="other")
    assert code == REFUSED and "requested by bot" in err, err
    assert _pipeline(proj) is None
    # the refusal did not use it up: its requester still can
    code, out, err = _spend(proj, ask_id)
    assert code == OK, out + err


def test_an_expired_answer_is_refused(proj):
    code, out, err = run_cli(proj, "config", "--set", "approvals.use_ttl_s", "1")
    assert code == OK, out + err
    ask_id = _request(proj)
    _answer(proj, ask_id)
    time.sleep(2.1)
    code, _o, err = _spend(proj, ask_id)
    assert code == REFUSED and "ago" in err, err
    assert _pipeline(proj) is None


def test_no_standing_rule_answers_a_config_change(proj):
    for key, value in (
        ("approvals.policy", '["complete_unavailable","skip_after_unavailable"]'),
        ("approvals.standing_window_s", "86400"),
        ("approvals.auto_approve_after_retries", "1"),
    ):
        code, out, err = run_cli(proj, "config", "--set", key, value)
        assert code == OK, out + err
    for _ in range(3):
        ask_id = _request(proj)
    assert not _asks(proj)[ask_id].get("answered_by"), _asks(proj)[ask_id]
    code, _o, err = _spend(proj, ask_id)
    assert code == REFUSED, err
    assert _pipeline(proj) is None
