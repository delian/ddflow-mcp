"""REV-unknown-author-fail-closed (operator, Qde49b1b560): an agent whose author model is
unknown is refused when it claims, with the way to declare one.

Exempt, because the author is declared for them or is a person's: a lane the launcher
reserved (it writes the lane's `session.started` right after the claim), a launched lane,
a user-run or worker session (`[controllers].role`), a re-claim of a lease already held.
`[lease].claim_needs_author = false` turns it off.
"""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.infra.log import EventLog
from ddflow.services.lanes import registry as REG


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_CLAIM_NEEDS_AUTHOR", "true")  # conftest turns it off
    monkeypatch.delenv("DDFLOW_AGENT_FAMILY", raising=False)


@pytest.fixture
def queue(repo):
    run_cli(repo, "init")
    for n in (1, 2, 3):
        code, out, err = run_cli(
            repo, "task", "add", f"T{n}", "--title", f"task {n}", "--globs", f"f{n}.py"
        )
        assert code == 0, out + err
    return repo


def _claim(repo, agent, item="T1", *extra):
    return run_cli(repo, "claim", item, *extra, agent=agent)


def _held(repo, item="T1"):
    return [e for e in EventLog(repo, "probe").read_all() if e.kind == "lease.acquired"]


def test_an_agent_with_no_declared_author_is_refused_with_the_way_out(queue):
    code, out, err = _claim(queue, "anon")
    text = out + err
    assert code == 3, text
    assert "session start --model" in text and "DDFLOW_AGENT_FAMILY" in text, text
    assert "claim_needs_author" in text, text
    assert _held(queue) == []


@pytest.mark.parametrize("model", ["claude-opus-5", "moonshotai/Kimi-K3.1-Pro", "claude"])
def test_a_declared_model_or_bare_family_may_claim(queue, model):
    code, out, err = run_cli(queue, "session", "start", "--model", model, agent="decl")
    assert code == 0, out + err
    code, out, err = _claim(queue, "decl")
    assert code == 0, out + err


def test_a_hook_session_after_the_declaration_does_not_strand_it(queue):
    run_cli(queue, "session", "start", "--model", "claude-opus-5", agent="decl")
    EventLog(queue, "decl").append("session.started", "h-late", {"tool": "hook"})
    assert _claim(queue, "decl")[0] == 0


def test_a_configured_family_is_an_author(queue, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT_FAMILY", "deepseek")
    assert _claim(queue, "anon")[0] == 0


def test_the_knob_turns_it_off(queue, monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_CLAIM_NEEDS_AUTHOR", "false")
    assert _claim(queue, "anon")[0] == 0


def test_a_lane_the_launcher_reserved_may_claim_before_it_declares(queue):
    REG.write(REG.Entry(lane="lane-x", holder="lane-x", repo=str(queue)))
    assert _claim(queue, "lane-x")[0] == 0


def test_a_launched_lane_is_exempt(queue):
    """A lane launched before the launcher declared models has only its `lane.launched` note."""
    EventLog(queue, "ctl").append(
        "session.note",
        "T1",
        {"text": "lane.launched " + json.dumps({"agent": "old-lane"}), "source": "lane-launch"},
    )
    assert _claim(queue, "old-lane")[0] == 0


@pytest.mark.parametrize("role", ["user", "worker"])
def test_a_user_run_or_worker_session_is_not_stranded(queue, monkeypatch, role):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_ROLE", role)
    assert _claim(queue, "by-hand")[0] == 0


def test_a_control_session_is_refused_like_anyone_and_can_declare(queue, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_ROLE", "control")
    assert _claim(queue, "coord")[0] == 3
    run_cli(queue, "session", "start", "--model", "claude-opus-5", agent="coord")
    assert _claim(queue, "coord")[0] == 0


def test_renewing_a_lease_already_held_is_not_refused(queue, monkeypatch):
    monkeypatch.setenv("DDFLOW_LEASE_CLAIM_NEEDS_AUTHOR", "false")
    assert _claim(queue, "anon")[0] == 0
    monkeypatch.setenv("DDFLOW_LEASE_CLAIM_NEEDS_AUTHOR", "true")
    assert _claim(queue, "anon")[0] == 0
