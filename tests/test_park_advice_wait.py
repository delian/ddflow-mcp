"""B-park-advice-wait-over-shell-timeout: the wait a lane is told to run must fit the shortest
shell limit of any harness (Kilo kills a shell command at 120 s), and be a knob."""

from __future__ import annotations

import re
from pathlib import Path

from ddflow.config import Config

SHELL_LIMIT_S = 120  # Kilo's default shell-tool limit, the shortest known


def _timeouts(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"wait --approval (?:<[^>]*>|\S+) --timeout (\d+)", text)]


def test_the_wait_knob_defaults_below_the_shortest_shell_limit():
    assert 0 < Config().agent.ask_wait_s < SHELL_LIMIT_S


def test_the_reoffer_answer_names_the_configured_wait():
    from ddflow.services.lanes import reoffer

    assert _timeouts(reoffer.ANSWER) == [Config().agent.ask_wait_s]
    assert _timeouts(reoffer.answer(45)) == [45]
    assert "--timeout 300" not in reoffer.answer(45)


def test_every_shipped_text_waits_within_the_shell_limit():
    root = Path(__file__).resolve().parents[1]
    for rel in (
        "ddflow/templates/prompts/agent_brief.md",
        "ddflow/templates/harness/opencode/instructions.md.j2",
        "docs/ddflow/question-relay.md",
    ):
        text = (root / rel).read_text()
        assert "--timeout 300" not in text, rel
        assert all(t < SHELL_LIMIT_S for t in _timeouts(text)), rel


def test_the_opencode_instructions_use_the_given_wait(tmp_path):
    from ddflow.services.lanes import opencode as OC

    assert _timeouts(OC.instructions("a", "i", tmp_path, ask_wait_s=33)) == [33]


def test_the_question_text_names_the_configured_wait(tmp_path):
    from ddflow.api.approvals_question import read_command

    assert read_command("Q1", wait_s=40) == "ddflow wait --approval Q1 --timeout 40"
    assert read_command("Q1") == "ddflow wait --approval Q1"
