"""The table from a question to the one command that answers it (IDX-route-guide).

An agent asked "is X done, what is left" ran about 19 commands, each reading the whole log,
where two answer it. The driver and `ddflow help viewers` carry one table; a row that names a
command, a flag or an MCP call that does not work would send every agent wrong, so each is
parsed by the real parser, checked by the real server, and run once on a small project.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest
from _cli_helpers import run_cli_here as run_cli

from ddflow.infra.log import EventLog
from ddflow.surfaces import cli
from ddflow.surfaces.mcp import TOOLS, Server

ROOT = Path(__file__).resolve().parents[1]
TEXTS = (
    "ddflow/templates/drivers/implement-phase.md",
    "docs/ddflow/drivers/implement-phase.md",
    "ddflow/templates/prompts/help/viewers.md",
)
HEADER = "| Question | Command | Over MCP |"

#: A change to a text reaches no import, and a renamed command reaches no text: always run.
ALWAYS = True

#: The question shapes the item lists; a row may be reworded, not dropped.
SHAPES = {
    "is a feature done": "plan request",
    "what is left in a phase": "phase list",
    "the state of many items": "show",
    "what needs a person": "coordinator-report",
}

#: More tasks than one page of `ddflow_list` (25), so a route that drops rows is seen.
TASKS = 30
#: What each placeholder of the table stands for in the project the routes are run on.
FILL = {
    "the question": "is the soft upgrade done",
    "phase": "P1",
    "A": "T01",
    "B": "T02",
    "C": "T03",
    "X": "soft upgrade",
    "title": "soft upgrade step 7",
    "word": "upgrade",
}


def _rows(text: str) -> list[tuple[str, str, str]]:
    assert text.count(HEADER) == 1, "one table, once"
    rows = []
    for line in text.split(HEADER, 1)[1].splitlines()[2:]:  # past the header's end and the rule
        if not line.startswith("|"):
            break
        rows.append(tuple(c.strip() for c in line.strip("|").split(" | ")))
    return rows


TABLE = _rows((ROOT / TEXTS[0]).read_text(encoding="utf-8"))
ROUTES = [m for _q, _c, m in TABLE if m != "shell only"]


def _filled(text: str) -> str:
    return re.sub(r"<([^>]*)>", lambda m: FILL[m.group(1)], text)


def _argv(cell: str) -> list[str]:
    """The words after `ddflow`, each `<placeholder>` as one real value."""
    m = re.fullmatch(r"`ddflow (.+)`", cell)
    assert m, f"one command in backticks, nothing else: {cell}"
    return shlex.split(_filled(m.group(1)))


def _call(cell: str) -> tuple[str, dict]:
    """`tool a=1 b=[x,y] c="two words"` as the tool and the typed arguments it stands for."""
    name, *words = shlex.split(_filled(cell.strip("`")))
    args: dict = {}
    for word in words:
        key, _, raw = word.partition("=")
        if raw.startswith("["):
            args[key] = raw.strip("[]").split(",")
        else:
            args[key] = {"true": True}.get(raw, int(raw) if raw.isdigit() else raw)
    return name, args


def _parses(argv: list[str]) -> bool:
    try:
        cli.build_parser().parse_args(argv)
    except SystemExit:
        return False
    return True


def _refused(route: str) -> str:
    """Why the server would refuse this route's arguments ("" when it takes them)."""
    name, args = _call(route)
    return Server._check_call(name, TOOLS.get(name), args, None)


def test_every_command_in_the_table_parses():
    bad = [cmd for _q, cmd, _m in TABLE if not _parses(_argv(cmd))]
    assert not bad, f"not a command ddflow has: {bad}"


def test_the_server_takes_every_mcp_route():
    assert ROUTES
    assert not {r: why for r in ROUTES if (why := _refused(r))}


@pytest.mark.parametrize(
    "gone", ["ddflow plan requests 'x'", "ddflow phase list --rowz x", "ddflow show --short A"]
)
def test_a_wrong_command_word_or_flag_is_seen(gone):
    """The check is not blind to a nested word or a flag that does not exist."""
    assert not _parses(_argv(f"`{gone}`"))


@pytest.mark.parametrize(
    ("route", "why"),
    [
        ("`ddflow_show ids=[A] compact=true`", "missing required argument(s): id"),
        ("`ddflow_shows id=A`", "unknown tool"),
        ("`ddflow_next phases=P1`", "unknown argument(s)"),
    ],
)
def test_a_wrong_mcp_route_is_seen(route, why):
    assert why in _refused(route)


@pytest.fixture
def project(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P1", {"title": "soft upgrade"})
    for i in range(1, TASKS + 1):
        log.append("task.added", f"T{i:02}", {"title": f"soft upgrade step {i}", "parent": "P1"})
    return repo


def test_every_command_in_the_table_answers(project):
    for question, cmd, _m in TABLE:
        code, out, err = run_cli(project, *_argv(cmd))
        assert (code, bool(out.strip())) == (0, True), (question, cmd, out + err)
        assert "PARTIAL" not in out + err, (question, cmd)


def test_every_mcp_route_answers(project):
    server = Server(project, called_from=project)
    for n, route in enumerate(ROUTES):
        name, args = _call(route)
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": n,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }
        )
        result = reply["result"]
        text = result["content"][0]["text"]
        assert not result.get("isError") and text.strip(), (route, text)
        if name == "ddflow_list":
            missing = [f"T{i:02}" for i in range(1, TASKS + 1) if f"T{i:02}" not in text]
            assert not missing, (route, "rows dropped", missing)
            assert '"truncated": true' not in json.dumps(result), route


def test_the_listed_question_shapes_each_have_a_row():
    commands = [cmd for _q, cmd, _m in TABLE]
    missing = [
        q for q, c in SHAPES.items() if not any(x.startswith(f"`ddflow {c} ") for x in commands)
    ]
    assert not missing


@pytest.mark.parametrize("rel", TEXTS)
def test_the_texts_carry_one_table_and_say_when_a_list_is_complete(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert _rows(text) == TABLE
    after = text.split(HEADER, 1)[1][:2000]
    assert re.search(r"complete\s+only\s+when", after)
    assert "`PARTIAL`" in after and "`truncated`" in after, "the shell's sign and MCP's"
