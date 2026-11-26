"""SJ-schedule-prompt-template: the MCP prompt `schedule` (templates/prompts/commands/schedule.md).

It walks an agent from plain words to `ddflow schedule add` with the CLOSED time grammar (natural
language stays outside ddflow: the agent translates, then shows the next five fire times from
`schedule preview` before saving), says an agent's new job starts DISABLED and a person enables it, and
shows list, edit, pause and remove. The examples are pinned against the grammar here: every `ddflow
schedule add|preview` line and every MCP args example in the template is RUN on a scratch project and
must succeed, so the examples cannot drift from what ddflow accepts."""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from test_help import mentions, unknown_mentions

from ddflow.core import schedule_spec as SS
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import prompts as P
from ddflow.surfaces.commands import schedule_args as SX

TEXT = P.resolve_command("schedule").text
#: A CLI example: one `ddflow schedule <verb> ...` inside backticks.
CLI = re.compile(r"`(ddflow schedule (?:add|preview) [^`]+)`")
#: An MCP example: the args array of the schedule action, as JSON inside backticks.
MCP = re.compile(r"`(\[\"(?:add|preview)\"[^`]*\])`")


def cli_examples() -> list[list[str]]:
    return [shlex.split(m)[2:] for m in CLI.findall(TEXT)]


def mcp_examples() -> list[list[str]]:
    return [json.loads(m) for m in MCP.findall(TEXT)]


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


def test_the_prompt_is_a_shipped_workflow_command_and_renders_in_the_sandbox(proj):
    assert "schedule" in P.COMMANDS
    title, what, args = P.COMMANDS["schedule"]
    assert title and what and args == ["scope"]
    out = P.render_command("schedule", proj, {"scope": "a nightly audit"})
    assert "ddflow schedule add" in out and "a nightly audit" in out


def test_it_has_examples_for_the_plain_words_the_item_names():
    assert len(cli_examples()) >= 6 and len(mcp_examples()) >= 2
    for words in ("in 5 minutes", "every 3rd week", "every 1st of January"):
        assert words in TEXT, f"no plain-words example for {words!r}"


@pytest.mark.parametrize("argv", cli_examples(), ids=lambda a: " ".join(a)[:60])
def test_every_cli_example_is_accepted_as_written(proj, argv):
    """Run as written on a scratch project: the grammar, the schema (SJ-fields) and the duplicate
    check all accept it. An `add` runs as a person, so it is saved."""
    code, out, err = run_cli(proj, "schedule", *argv)
    assert code == 0, f"{' '.join(argv)}: {err or out}"


@pytest.mark.parametrize("args", mcp_examples(), ids=lambda a: " ".join(a)[:60])
def test_every_mcp_example_is_accepted_as_written(proj, args):
    out = SX.run_args(proj, args, agent="an-agent")
    assert out.exit == 0, f"{args}: {out.reason}"
    if args[0] == "add":
        assert out.data.get("proposed") is True  # an agent's job is proposed, disabled
        # the zone the example asks for is the one saved: in the spec, read back from the log
        job = fold(EventLog(proj, "r").read_all(), strict=False).schedules[args[1]]
        zones = {SS.parse(f, t[f]).zone for t in job.triggers for f in SS.FORMS if f in t}
        assert zones == {"UTC"}, (job.tz, job.triggers)  # in the spec: independent of the host zone


def test_every_time_spec_in_the_examples_parses_with_the_closed_grammar():
    seen = 0
    for argv in cli_examples():
        for i, word in enumerate(argv):
            form = word.removeprefix("--")
            if word.startswith("--") and form in SS.FORMS:
                SS.parse(form, argv[i + 1])
                seen += 1
        if argv[0] == "preview":
            SS.parse(argv[1], argv[2])
            seen += 1
    assert seen >= 6


def test_it_states_the_rules_an_agent_must_keep():
    low = TEXT.lower()
    assert "disabled" in low and "a person enables" in low
    assert "schedule preview" in TEXT and "five" in low
    assert "never invent" in low  # no field outside the schema
    for verb in ("schedule list", "schedule edit", "schedule pause", "schedule remove"):
        assert f"ddflow {verb}" in TEXT


def test_it_names_only_real_commands():
    unknown = unknown_mentions(mentions(TEXT))
    assert not unknown, f"the schedule prompt names commands that do not exist: {unknown}"
