"""`ddflow adopt` installs the prompt-capture hook for every agent ddflow has a hook WRITER for,
not only the claude/gemini table rows (B-cursor-adopt-skips-hooks)."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.services import harnessreg as HR
from ddflow.services import hookwriters as HW


def _hooks(repo, rel):
    return json.loads((repo / rel).read_text())


def test_adopt_cursor_writes_the_prompt_hook(repo):
    assert run_cli(repo, "adopt", "--agents", "cursor")[0] == 0
    text = (repo / ".cursor/hooks.json").read_text()
    assert "beforeSubmitPrompt" in text and "run prompt --harness cursor" in text
    # only prompt capture is installed by adopt; the rest stays `ddflow hooks install`
    assert "preToolUse" not in text and "sessionEnd" not in text


def test_adopt_cursor_twice_does_not_duplicate_the_hook(repo):
    assert run_cli(repo, "adopt", "--agents", "cursor")[0] == 0
    first = (repo / ".cursor/hooks.json").read_text()
    assert run_cli(repo, "adopt", "--agents", "cursor")[0] == 0
    assert (repo / ".cursor/hooks.json").read_text() == first


def _writer_agents():
    return sorted(
        h.id for h in HR.load() if not HW.unsupported(h) and h.id not in ("claude", "gemini")
    )


@pytest.mark.parametrize("agent", _writer_agents())
def test_every_writer_agent_gets_its_prompt_hook_on_adopt(repo, agent):
    h = next(x for x in HR.load() if x.id == agent)
    assert run_cli(repo, "adopt", "--agents", agent)[0] == 0
    assert (repo / h.hooks.file).is_file(), f"{agent}: adopt wrote no {h.hooks.file}"
    assert h.hooks.events["prompt"] in (repo / h.hooks.file).read_text()
