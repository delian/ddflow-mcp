"""Which MCP calls answer from the State the server keeps (B-perf-mcp-start, D-perf-index 4).

Tools that only read, named one by one: a tool that is not here loads the log as before, so a new
one is slow until somebody has looked at it, never wrong. `services.logview.Resident` keeps the
State right: it takes in what any process appended, and reads the log whole after anything else.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from ..tools.tiers import resolve_state_cache
from ._core import _surf

if TYPE_CHECKING:
    from ...api.surf_mcp import Resident

READS = frozenset(
    {
        "ddflow_bug_search",
        "ddflow_gate_status",
        "ddflow_list",
        "ddflow_recall",
        "ddflow_show",
    }
)


def resident_for(repo: Path) -> Resident | None:
    """What a new server keeps its State in; None when `[mcp].state_cache` is off."""
    return _surf().Resident() if resolve_state_cache(repo) else None


@contextlib.contextmanager
def held_state(server, name: str) -> Iterator[None]:
    """The scope of one call: over the server's own State for a tool in `READS`."""
    if name not in READS or server.resident is None:
        yield
        return
    with server.resident.scope():
        yield
