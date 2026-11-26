"""One `max_limit(kind)`; `limit 0` means "the most" on the CLI as on MCP (B3b3ba22d4b).

The per-kind maximum (search 200, session list and record lists 1000) was mapped in three places
(`api.viewers.empty_list`, `surfaces.mcp_bound.bound_list`, `surfaces.tools.operations._limit`,
which sent a session list to the record-list maximum), and the search and session engines refused
`limit 0` ("limit must be at least 1") while the MCP tool said 0 is the most.
"""

from __future__ import annotations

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
    assert _limit({"kind": "session", "limit": 0}) == 7
    assert _limit({"kind": "search", "limit": 0}) == L.SEARCH_MAX_LIMIT


def test_search_limit_zero_is_the_most_not_a_refusal(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "find me please")
    code, out, err = run_cli(repo, "search", "find", "--limit", "0")
    assert code in (0, 2), out + err
    assert "limit must be at least 1" not in out + err


def test_session_list_limit_zero_is_the_most_not_a_refusal(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "session", "list", "--limit", "0")
    assert "limit must be at least 1" not in out + err, (code, out, err)
