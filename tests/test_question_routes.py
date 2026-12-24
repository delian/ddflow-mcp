"""The table from a question to the one command that answers it (IDX-route-guide).

An agent asked "is X done, what is left" ran about 19 commands, each reading the whole log,
where two answer it. The driver and `ddflow help viewers` carry one table; a row that names a
command, a flag or an MCP tool that does not exist would send every agent wrong, so each is
parsed against the real parser and the real tool list.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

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


def _rows(text: str) -> list[tuple[str, str, str]]:
    assert text.count(HEADER) == 1, "one table, once"
    rows = []
    for line in text.split(HEADER, 1)[1].splitlines()[2:]:  # past the header's end and the rule
        if not line.startswith("|"):
            break
        rows.append(tuple(c.strip() for c in line.strip("|").split(" | ")))
    return rows


def _table() -> list[tuple[str, str, str]]:
    return _rows((ROOT / TEXTS[0]).read_text(encoding="utf-8"))


def _argv(cell: str) -> list[str]:
    """The words after `ddflow`, each `<placeholder>` as one plain word."""
    m = re.fullmatch(r"`ddflow (.+)`", cell)
    assert m, f"one command in backticks, nothing else: {cell}"
    return shlex.split(re.sub(r"<[^>]*>", "x", m.group(1)))


def _parses(argv: list[str]) -> bool:
    try:
        cli.build_parser().parse_args(argv)
    except SystemExit:
        return False
    return True


def test_every_command_in_the_table_parses():
    bad = [cmd for _q, cmd, _m in _table() if not _parses(_argv(cmd))]
    assert not bad, f"not a command ddflow has: {bad}"


@pytest.mark.parametrize(
    "gone", ["ddflow plan requests 'x'", "ddflow phase list --rowz x", "ddflow show --short A"]
)
def test_a_wrong_command_word_or_flag_is_seen(gone):
    """The check is not blind to a nested word or a flag that does not exist."""
    assert not _parses(_argv(f"`{gone}`"))


def _refused(route: str) -> str:
    """Why the server would refuse this route's arguments ("" when it takes them)."""
    name, *args = route.strip("`").split()
    given = dict.fromkeys((a.split("=")[0] for a in args), "x")
    return Server._check_call(name, TOOLS.get(name), given, None)


def test_the_server_takes_every_mcp_route():
    routes = [m for _q, _c, m in _table() if m != "shell only"]
    assert routes
    assert not {r: why for r in routes if (why := _refused(r))}


@pytest.mark.parametrize(
    "route",
    ["`ddflow_show ids= compact=true`", "`ddflow_shows id=`", "`ddflow_next phases=`"],
)
def test_a_wrong_mcp_route_is_seen(route):
    """A missing required argument, an unknown tool, an unknown argument."""
    assert _refused(route)


def test_the_listed_question_shapes_each_have_a_row():
    commands = [cmd for _q, cmd, _m in _table()]
    missing = [
        q for q, c in SHAPES.items() if not any(x.startswith(f"`ddflow {c} ") for x in commands)
    ]
    assert not missing


@pytest.mark.parametrize("rel", TEXTS)
def test_the_texts_carry_one_table_and_say_when_a_list_is_complete(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert _rows(text) == _table()
    after = text.split(HEADER, 1)[1][:1500]
    assert re.search(r"complete\s+only\s+when", after) and "PARTIAL" in after
