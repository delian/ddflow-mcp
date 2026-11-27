"""The most rows a list, a search and a session list give (`limit 0` asks for it).

One place, read by the engines (`services.viewers`, `search`, `session_view`) and by the
MCP surface that words it in a tool description and a truncation note, which may not import
the engines (B-list-cap-hardcoded-and-search-note)."""

from __future__ import annotations

LIST_MAX_LIMIT = 1000
SEARCH_MAX_LIMIT = 200
SESSION_MAX_LIMIT = 1000


def max_limit(kind: str) -> int:
    """The most rows ``kind`` gives (`limit 0` asks for it): a search, a session list, else a
    record list. The one map every caller asks (B3b3ba22d4b). Read at call time, so the
    constants above stay the single source."""
    if kind == "search":
        return SEARCH_MAX_LIMIT
    if kind == "session":
        return SESSION_MAX_LIMIT
    return LIST_MAX_LIMIT
