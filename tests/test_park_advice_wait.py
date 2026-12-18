"""B-park-advice-wait-over-shell-timeout: the wait a lane is told to run must fit the shortest
shell limit any harness declares (Kilo kills a shell command at 120 s), and be a knob."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.config_sections.agent import ASK_WAIT_MAX_S
from ddflow.services import harnessreg

ROOT = Path(__file__).resolve().parents[1]
WAIT = r"wait --approval (?:<[^>]*>|\S+) --timeout (\d+)"


def _timeouts(text: str) -> list[int]:
    return [int(n) for n in re.findall(WAIT, text)]


def _shortest_declared_shell_limit() -> int:
    return min(h.mcp.shell_timeout_s for h in harnessreg.load() if h.mcp.shell_timeout_s)


def test_the_descriptors_declare_a_shell_limit_and_the_knob_stays_under_it():
    declared = {h.id: h.mcp.shell_timeout_s for h in harnessreg.load()}
    for name in ("kilo", "opencode"):  # the shell-tool harnesses that kill a long command
        assert declared.get(name), f"{name} declares no [mcp].shell_timeout_s"
    limit = _shortest_declared_shell_limit()
    assert 0 < Config().agent.ask_wait_s <= ASK_WAIT_MAX_S < limit


def test_a_wait_over_the_ceiling_is_refused(repo):
    from conftest import run_cli

    assert run_cli(repo, "config", "--set", "agent.ask_wait_s", "300")[0] != 0
    assert run_cli(repo, "config", "--set", "agent.ask_wait_s", str(ASK_WAIT_MAX_S))[0] == 0


def test_the_reoffer_answer_names_the_configured_wait():
    from ddflow.services.lanes import reoffer

    assert _timeouts(reoffer.ANSWER) == [Config().agent.ask_wait_s]
    assert _timeouts(reoffer.answer(45)) == [45]
    assert "--timeout 300" not in reoffer.answer(45)


@pytest.mark.parametrize("wait", [90, 33])
def test_the_opencode_instructions_render_the_given_wait(tmp_path, wait):
    from ddflow.services.lanes import opencode as OC

    assert _timeouts(OC.instructions("a", "i", tmp_path, ask_wait_s=wait)) == [wait]


def test_the_default_render_of_both_templates_fits_the_limit(tmp_path):
    from ddflow.services.lanes import opencode as OC

    default = OC.instructions("a", "i", tmp_path)
    brief = (ROOT / "ddflow/templates/prompts/agent_brief.md").read_text()
    assert "{{ ask_wait_s }}" in brief  # the brief renders the configured value
    for text in (default, brief.replace("{{ ask_wait_s }}", "90")):
        got = _timeouts(text)
        assert got and all(t <= ASK_WAIT_MAX_S for t in got), text[:80]
    docs = _timeouts((ROOT / "docs/ddflow/question-relay.md").read_text())
    assert docs and all(t <= ASK_WAIT_MAX_S for t in docs), docs


@pytest.mark.parametrize(
    "template", ["prompts/agent_brief.md", "harness/opencode/instructions.md.j2"]
)
def test_the_wait_expression_is_plain_so_the_stdlib_fallback_renders_it(template):
    """The stdlib renderer (no Jinja2) takes only a plain `{{ name }}`: a filter such as
    `| default(90)` makes it raise, so every production render path supplies the value."""
    import re

    text = (ROOT / "ddflow/templates" / template).read_text()
    assert re.search(r"{{\s*ask_wait_s\s*}}", text)
    assert not re.search(r"{{\s*ask_wait_s\s*\|", text)


def test_the_question_names_the_configured_wait_in_next_and_text(tmp_path):
    from ddflow.api.approvals_question import read_command

    assert read_command("Q1", wait_s=40) == "ddflow wait --approval Q1 --timeout 40"


def test_a_filed_question_bounds_the_wait_in_next_and_in_text(repo, monkeypatch):
    from ddflow.api.approvals_question import approvals_question

    monkeypatch.setenv("DDFLOW_AGENT_ASK_WAIT_S", "40")
    out = approvals_question(repo, "Which port?", agent="lane-a")
    assert out.data["next"].endswith("--timeout 40"), out.data
    assert "--timeout 40`" in out.data["text"]


def test_an_unanswered_wait_retries_with_the_same_bound():
    from ddflow.api.lifecycle import wait_question as WQ

    v = {"status": "waiting", "why": ""}
    text = WQ._advice(v, "Q1", "ITEM", None, 40)
    assert _timeouts(text) == [40, 40], text  # the retry and the park next command


@pytest.mark.parametrize(("setting", "want"), [(None, 90), ("40", 40)])
def test_the_agent_brief_renders_the_configured_wait(repo, setting, want):
    from conftest import run_cli

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    if setting:
        assert run_cli(repo, "config", "--set", "agent.ask_wait_s", setting)[0] == 0
    code, out, err = run_cli(repo, "brief", "--for-agent", "sub-1", "T1")
    assert code == 0, err
    assert _timeouts(out) == [want], out[-600:]


def test_an_ordinary_approval_still_pending_retries_with_the_same_bound():
    from ddflow.api.lifecycle import wait_approval as WA

    v = {"status": "waiting", "why": "nobody has answered"}
    assert _timeouts(WA._approval_advice(v, "A1", 40)) == [40]
    assert _timeouts(WA._approval_outcome(v, {}, 3.0, "A1", 40).reason) == [40]


@pytest.mark.parametrize("ask_id", [None, "Qabcdef0123"])
def test_an_operator_refusal_route_bounds_its_wait(ask_id):
    from ddflow.services.approvals import hints

    assert _timeouts(hints.route(ask_id)) == [Config().agent.ask_wait_s]
    assert _timeouts(hints.route(ask_id, wait_s=45)) == [45]


def test_an_operator_refusal_route_follows_the_effective_config(repo, monkeypatch):
    from conftest import run_cli

    from ddflow.services.approvals import hints

    assert run_cli(repo, "config", "--set", "agent.ask_wait_s", "40")[0] == 0
    assert _timeouts(hints.route("Qabcdef0123", repo=repo)) == [40]
    monkeypatch.setenv("DDFLOW_AGENT_ASK_WAIT_S", "35")
    assert _timeouts(hints.route("Qabcdef0123", repo=repo)) == [35]


@pytest.mark.parametrize("asked", [300, 111, 0, -5])
def test_the_reoffer_answer_clamps_a_wait_outside_the_envelope(asked):
    from ddflow.services.lanes import reoffer

    got = _timeouts(reoffer.answer(asked))
    assert got and 1 <= got[0] <= ASK_WAIT_MAX_S, got


@pytest.mark.parametrize("asked", [300, 111])
def test_the_refusal_route_clamps_a_wait_outside_the_envelope(asked):
    from ddflow.services.approvals import hints

    got = _timeouts(hints.route("Qabcdef0123", wait_s=asked))
    assert got and 1 <= got[0] <= ASK_WAIT_MAX_S, got


def test_the_refusal_route_reads_the_environment_outside_a_repository(tmp_path, monkeypatch):
    from ddflow.services.approvals import hints

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DDFLOW_AGENT_ASK_WAIT_S", "40")
    assert _timeouts(hints.route("Qabcdef0123")) == [40]


def test_the_refusal_route_says_the_wait_is_bounded_and_to_repeat_it():
    from ddflow.services.approvals import hints

    assert "blocks until it is answered" not in hints.route("Qabcdef0123")
    assert "again" in hints.route("Qabcdef0123")


def test_the_refusal_route_clamps_an_explicit_zero_wait_to_the_floor():
    from ddflow.services.approvals import hints

    assert _timeouts(hints.route("Qabcdef0123", wait_s=0)) == [1]


def test_the_refusal_route_survives_a_removed_working_directory(tmp_path, monkeypatch):
    from ddflow.services.approvals import hints

    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert _timeouts(hints.route("Qabcdef0123")) == [Config().agent.ask_wait_s]


@pytest.mark.parametrize("ask_id", [None, "Qabcdef0123"])
def test_the_refusal_route_keeps_its_re_run_instruction_intact(ask_id):
    from ddflow.services.approvals import hints

    text = hints.route(ask_id)
    assert "not yours. Re-run this command" in text or "re-run this command" in text, text
    assert ".-run" not in text
