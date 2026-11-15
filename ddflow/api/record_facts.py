"""What search and recall cover, for the record parity audit (`surfaces.record_parity`).

The audit lives in `surfaces` (it reads the CLI and the MCP families) and surfaces reach
services and infra only through this package, so the two facts it needs from below are here.
"""

from __future__ import annotations

from ..infra.store import recall_sources
from ..services import search


def search_kinds() -> set[str]:
    """The kinds ``ddflow search --kind`` takes now."""
    return set(search.kind_names())


def recall_tables() -> set[str]:
    """The source tables ``ddflow recall`` searches now."""
    return {table for table, _label, _hint in recall_sources()}
