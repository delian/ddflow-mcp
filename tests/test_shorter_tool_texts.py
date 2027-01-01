"""TK-shorter-update-wait: the listed texts of ddflow_update and ddflow_wait are short, and what a mistake
destroys or hangs on is still said. The wording was tried on three model families (see the task)."""

from __future__ import annotations

import json

import pytest

from ddflow.surfaces import mcp

#: Bytes of the compact entry: what each was cut from, 3306 and 3225, with a little room.
MOST = {"ddflow_update": 2400, "ddflow_wait": 2200}


def _entry(name: str) -> dict:
    spec = mcp.TOOLS[name]
    return {"name": name, "description": spec["description"], "inputSchema": mcp._schema(spec)}


@pytest.mark.parametrize("name", MOST)
def test_the_entry_stays_short(name):
    assert len(json.dumps(_entry(name), separators=(",", ":"))) <= MOST[name]


@pytest.mark.parametrize(
    ("arg", "words"),
    [
        ("globs", "REPLACES the list (a claimed item's lease too); the result names what it dropped. "
         "Empty: none, and a fix task then takes none from its bug."),
        ("body", "REPLACES the body."),
        ("needs", "Pass an EMPTY string to clear them"),
        ("resources", "Empty clears."),
        ("parent", "empty makes it top level"),
        ("set", "`id` may be kind:id."),
    ],
)  # fmt: skip
def test_what_replaces_or_clears_is_said_word_for_word(arg, words):
    assert words in _entry("ddflow_update")["inputSchema"]["properties"][arg]["description"]


def test_what_a_wait_must_say_is_there():
    wait = _entry("ddflow_wait")
    for words in ("Exit 0: claim now", "Exit 2:", "AT ONCE", "give `lease`"):
        assert words in wait["description"]
    timeout = wait["inputSchema"]["properties"]["timeout"]["description"]
    assert "300" in timeout and "1800" in timeout and "0 asks without waiting" in timeout
