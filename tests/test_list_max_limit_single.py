"""One `max_limit(kind)`; `limit 0` means "the most" on the CLI as on MCP (B3b3ba22d4b).

The per-kind maximum (search 200, session list and record lists 1000) was mapped in three places
(`api.viewers.empty_list`, `surfaces.mcp_bound.bound_list`, `surfaces.tools.operations._limit`,
which sent a session list to the record-list maximum), and the search and session engines refused
`limit 0` ("limit must be at least 1") while the MCP tool said 0 is the most.
"""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.core import limits as L
from ddflow.surfaces.tools.operations import _limit


@pytest.mark.parametrize(
    ("kind", "want"),
    [
        ("search", L.SEARCH_MAX_LIMIT),
        ("session", L.SESSION_MAX_LIMIT),
        ("task", L.LIST_MAX_LIMIT),
        ("bug", L.LIST_MAX_LIMIT),
    ],
)
def test_one_function_names_each_kinds_maximum(kind, want):
    assert L.max_limit(kind) == want


def test_the_mcp_list_tool_asks_the_same_function(monkeypatch):
    monkeypatch.setattr(L, "SESSION_MAX_LIMIT", 7)
    monkeypatch.setattr(L, "SEARCH_MAX_LIMIT", 5)
    monkeypatch.setattr(L, "LIST_MAX_LIMIT", 9)
    assert _limit({"kind": "session", "limit": 0}) == 7
    assert _limit({"kind": "search", "limit": 0}) == 5
    assert _limit({"kind": "task", "limit": 0}) == 9


def _repo_with(repo, tasks: int = 0, sessions: int = 0):
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    for n in range(tasks):
        run_cli(repo, "task", "add", f"T{n}", "--title", f"findable widget {n}")
    for n in range(sessions):
        run_cli(repo, "--agent", f"a{n}", "session", "start")
    events = EventLog(repo).read_all()
    return fold(events, strict=False), events, Config.load(repo)


def test_search_limit_zero_gives_the_kinds_maximum(repo, monkeypatch):
    from ddflow.services import search as S

    st, events, cfg = _repo_with(repo, tasks=4)
    monkeypatch.setattr(L, "SEARCH_MAX_LIMIT", 3)
    got = S.search(st, events, cfg, "findable", limit=0)
    assert got.limit == 3 and len(got.rows) == 3
    assert len(S.search(st, events, cfg, "findable", limit=1).rows) == 1


def test_session_list_limit_zero_gives_the_kinds_maximum(repo, monkeypatch):
    from ddflow.services import session_view as SV

    _st, events, cfg = _repo_with(repo, sessions=3)
    monkeypatch.setattr(L, "SESSION_MAX_LIMIT", 2)
    got = SV.list_sessions(events, cfg, limit=0)
    assert got.limit == 2 and len(got.rows) == 2 and got.total >= 3


def test_the_cli_takes_limit_zero_and_answers(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "find me please")
    code, out, err = run_cli(repo, "search", "find", "--limit", "0")
    assert code == 0 and "T1" in out, (code, out, err)
    for n in range(3):
        run_cli(repo, "--agent", f"a{n}", "session", "start")
    code, out, err = run_cli(repo, "--json", "session", "list", "--limit", "0")
    assert code == 0, (code, out, err)
    assert len(json.loads(out)["rows"]) >= 3, out
    code, out, err = run_cli(repo, "--json", "session", "list", "--limit", "1")
    assert code == 0 and len(json.loads(out)["rows"]) == 1, out


def test_the_empty_list_and_the_mcp_note_ask_the_same_map(monkeypatch):
    from ddflow.api.viewers import empty_list
    from ddflow.surfaces.mcp_bound import bound_list

    monkeypatch.setattr(L, "SEARCH_MAX_LIMIT", 7)
    assert empty_list("search", 0)["limit"] == 7
    body = {"record_kind": "search", "truncated": True, "rows": [{}], "shown": 1,
            "total": 9, "limit": 7, "next": None}  # fmt: skip
    _body, note = bound_list(body, {"kind": "search", "limit": 7})
    assert note and "raise limit" not in note  # 7 is the most a search gives now
