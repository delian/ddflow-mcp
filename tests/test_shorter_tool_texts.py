"""TK-shorter-update-wait: the listed texts of ddflow_update and ddflow_wait are short, and what a mistake
destroys or hangs on is still said. The wording was tried on three model families (see the task)."""

from __future__ import annotations

import json

import pytest

from ddflow.surfaces import mcp

#: Bytes of the compact entry: what each was cut from, 3306 and 3225, with a little room. Of ddflow_wait
#: 252 are the rules of `lease` put back, which tests/test_wait_lease_target.py protects (Bdfde8a5f7f).
MOST = {"ddflow_update": 2650, "ddflow_wait": 2420}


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
        ("allow_unknown_needs", "Off, an unknown id is refused."),
        ("landed_paths", "or alone once a landing is recorded"),
    ],
)  # fmt: skip
def test_what_replaces_or_clears_is_said_word_for_word(arg, words):
    assert words in _entry("ddflow_update")["inputSchema"]["properties"][arg]["description"]


def test_what_a_wait_must_say_is_there():
    wait = _entry("ddflow_wait")
    for words in ("Exit 0: claim now", "Exit 2:", "AT ONCE", "give `lease`"):
        assert words in wait["description"]
    said = {k: v["description"] for k, v in wait["inputSchema"]["properties"].items()}
    assert "this waiter when its wake fires: '' = it polls `ddflow wait`" in said["notify"]
    assert "question or approval" in said["asks"] and "Resume with the token" in said["asks"]
    assert "item, phase, lease and globs given with it win" in said["token"]
    timeout = wait["inputSchema"]["properties"]["timeout"]["description"]
    assert "300" in timeout and "1800" in timeout and "0 asks without waiting" in timeout


@pytest.mark.parametrize(
    ("arg", "begins"),
    [("needs", "Comma-separated ids it depends on."), ("parent", "Move the task under this phase")],
)
def test_the_family_tool_still_says_what_an_argument_means_for_an_update(
    monkeypatch, tmp_path, arg, begins
):
    """A family lists the longest text among its members: a shorter one here would show another
    member's, such as `split`'s "for the FIRST child", to whoever updates an item."""
    monkeypatch.setenv("DDFLOW_MCP_TOOLS", "lean")
    listed = mcp.Server(tmp_path, "x").handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    family = tools["ddflow_task"]["inputSchema"]["properties"]
    assert family[arg]["description"].startswith(begins)
