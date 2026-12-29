"""B-spawn-task-text-not-in-brief: the text of `ddflow spawn --run --task T` reaches the lane.

Trial 4 was started with instructions in `--task`; the launch dropped them without a word, so the
lane never saw them. They belong in both places a lane can read: the prompt its agent starts with
and the brief kept in its work directory. Only the FAKE agent runs, as in test_spawn_resume.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_spawn_resume import (  # noqa: F401 -- the autouse environment and the project
    _clean_env,
    _ended,
    _starts,
    proj,
    spawn,
)
from test_spawn_run import _nothing_started

from ddflow.services.lanes import registry as REG

TASK = "    ddflow bug found  # an indented first line\nFile every surprise as a bug.\nEnd with a report of five parts."
RUN = ("--run", "--template", "cl", "--item", "X-1")


def _launch(repo: Path, *more: str) -> str:
    code, got, raw = spawn(repo, *RUN, *more)
    assert code == 0, raw
    lane = got["lane"]["id"]
    wait_until(lambda: _ended(repo, lane), scaled(60))
    return lane


def _brief(repo: Path, lane: str) -> str:
    return (repo / ".ddflow/local/work" / lane / "brief.md").read_text(encoding="utf-8")


def test_the_task_of_a_run_is_in_the_agents_prompt_and_in_the_kept_brief(proj, tmp_path):  # noqa: F811
    lane = _launch(proj, "--task", TASK)
    prompt = _starts(tmp_path)[0]["prompt"]
    assert TASK in prompt, "the agent never saw the task"
    assert "X-1" in prompt.split(TASK)[0], "the item's own seed still comes first"
    assert TASK.strip() in _brief(proj, lane), "a line of the brief: only its outer blanks go"


def test_a_run_without_a_task_says_nothing_of_one(proj, tmp_path):  # noqa: F811
    lane = _launch(proj)
    assert "coordinator" not in _starts(tmp_path)[0]["prompt"]
    assert "Note from the coordinator" not in _brief(proj, lane)


def test_the_mcp_run_carries_the_task_too(proj, tmp_path):  # noqa: F811
    from helpers import rpc_call, tool_json

    from ddflow.surfaces.mcp import Server

    got = tool_json(
        rpc_call(Server(proj), "ddflow_spawn", run=True, template="cl", item="X-1", task=TASK)
    )
    lane = got["lane"]["id"]
    wait_until(lambda: _ended(proj, lane), scaled(60))
    assert TASK in _starts(tmp_path)[0]["prompt"]


def test_a_resume_still_sends_only_its_own_task(proj, tmp_path):  # noqa: F811
    lane = _launch(proj, "--task", TASK)
    code, _got, raw = spawn(proj, "resume", lane, "--task", "now add the test")
    assert code == 0, raw
    wait_until(lambda: len(_starts(tmp_path)) == 2 and _ended(proj, lane), scaled(60))
    prompt = _starts(tmp_path)[1]["prompt"].strip()
    assert prompt.endswith("[X-1] now add the test") and TASK not in prompt


@pytest.mark.parametrize("letter", ["x", "é"], ids=["plain", "escaped"])
def test_a_task_the_registry_cannot_hold_is_refused_and_starts_nothing(proj, letter):  # noqa: F811
    code, _got, raw = spawn(proj, *RUN, "--task", letter * (REG.MAX_ENTRY_BYTES - 1_000))
    assert code == 3 and "task_too_large" in raw
    _nothing_started(proj)


def test_a_plan_with_a_task_does_not_say_a_run_cannot_carry_it(proj):  # noqa: F811
    _code, out, _err = run_cli(
        proj, "--json", "spawn", "--plan", "--worker", "claude", "--item", "X-1", "--task", TASK
    )
    plan = json.loads(out)["plan"]
    why = json.dumps(plan)
    assert "carries no --task" not in why and "spawn --run --task" in why
