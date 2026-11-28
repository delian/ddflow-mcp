"""`split into=` over MCP cuts only before `<id>=`, and an id with spaces or brackets is refused
(B3c5a0dc18d).

`ddflow_split into="A=Title one, with a comma,B=Title two"` split the string at EVERY comma, so
the title's comma became an extra item whose id was the whole fragment (spaces, parentheses and
all). The MCP string is now cut only where the next `<id>=` begins (a list of bare ids still
splits at each comma), and new item ids may not hold whitespace, brackets, quotes or commas --
for split and `task add` alike.
"""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.services.items import bad_id
from ddflow.surfaces.mcp import Server


def _mcp(repo, name: str, **args) -> dict:
    reply = Server(repo, called_from=repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    return reply["result"]


def _items(repo) -> dict:
    _code, out, _err = run_cli(repo, "--json", "list", "task", "--limit", "0")
    return {r["id"]: r for r in json.loads(out)["rows"]}


def test_a_comma_inside_a_title_stays_in_the_title(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    res = _mcp(repo, "ddflow_split", id="P1", into="P1.a=Title one, with a comma,P1.b=Title two")
    assert not res.get("isError"), res
    rows = _items(repo)
    assert rows["P1.a"]["title"] == "Title one, with a comma"
    assert rows["P1.b"]["title"] == "Title two"
    assert not [i for i in rows if " " in i or "(" in i], sorted(rows)


def test_bare_ids_still_split_at_each_comma(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    res = _mcp(repo, "ddflow_split", id="P1", into="P1.a, P1.b")
    assert not res.get("isError"), res
    assert {"P1.a", "P1.b"} <= set(_items(repo))


@pytest.mark.parametrize("bad", ["a b", "x (y", "z)", "[continue]", "q,r", 'w"v', "tab\there"])
def test_an_id_with_spaces_brackets_quotes_or_commas_is_refused(bad):
    assert bad_id(bad), bad


@pytest.mark.parametrize("good", ["T1", "fix-B3c5a0dc18d", "P1.a", "D-x_y-2026-11-27", "AUM.2"])
def test_ordinary_ids_are_accepted(good):
    assert bad_id(good) == ""


def test_task_add_refuses_an_id_with_spaces(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "task", "add", "a (b)", "--title", "t")
    assert code != 0 and "a (b)" in out + err, (code, out, err)


def test_one_spec_per_line_keeps_commas_and_equals_in_titles(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    into = "P1.a=Bump GOPROXY=direct, GOFLAGS=-mod=mod\nP1.b=Done"
    res = _mcp(repo, "ddflow_split", id="P1", into=into)
    assert not res.get("isError"), res
    rows = _items(repo)
    assert rows["P1.a"]["title"] == "Bump GOPROXY=direct, GOFLAGS=-mod=mod"
    assert "GOFLAGS" not in rows


def test_auto_numbered_parts_still_split(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    res = _mcp(repo, "ddflow_split", id="P1", into="=first part,=second part")
    assert not res.get("isError"), res
    titles = {r["title"] for i, r in _items(repo).items() if i != "P1"}
    assert {"first part", "second part"} <= titles, titles


def test_a_split_part_with_spaces_in_its_id_is_refused(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    res = _mcp(repo, "ddflow_split", id="P1", into="a b, c d")
    assert res.get("isError"), res
    assert not {"a b", "c d"} & set(_items(repo))


@pytest.mark.parametrize(
    ("into", "want"),
    [
        ("P1.a=Use x,y z,P1.b=Two", ["P1.a=Use x,y z", "P1.b=Two"]),
        ("A=One, B=Two,C=Three", ["A=One", "B=Two", "C=Three"]),
        ("P1.a=one, P1.b=two", ["P1.a=one", "P1.b=two"]),
        ("A=Docs for , = and !=, B=Two", ["A=Docs for , = and !=", "B=Two"]),
        ("=first part,=second, two parts", ["=first part", "=second, two parts"]),
        ("A=Fix x, and y,B=Two", ["A=Fix x, and y", "B=Two"]),
        ("=first, =second", ["=first", "=second"]),
    ],
)
def test_specs_are_cut_only_before_the_next_id(into, want):
    from ddflow.surfaces.declared.queue import _into_specs

    assert _into_specs(into) == want


@pytest.mark.parametrize(
    "into", ["P1.a=one,P1.b,P1.c=three", "P1.a=one, P1.b, P1.c=three", "P1.a=one, P1.b"]
)
def test_a_bare_id_glued_into_a_titled_list_is_refused_not_folded(repo, into):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "P1", "--title", "parent")
    res = _mcp(repo, "ddflow_split", id="P1", into=into)
    assert res.get("isError"), res
    assert "P1.b" in json.dumps(res)
    assert not {"P1.a", "P1.b", "P1.c"} & set(_items(repo))
