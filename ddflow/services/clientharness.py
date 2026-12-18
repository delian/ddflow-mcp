"""Which harness a connecting client is: what the controller binding and the first call of an
MCP connection both ask. Below `api`, so either can ask without importing the other."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..adapters.env import DEFAULT as ENV
from . import harnessreg as HR


def harness_of(client_info: Mapping[str, Any], environ: Mapping[str, str] | None = None) -> str:
    """The descriptor id of the connecting agent: its session variable, else its
    ``clientInfo.name`` containing a descriptor id or family. "" when it cannot be told."""
    if found := HR.detect(ENV.snapshot() if environ is None else environ):
        return found
    name = str(client_info.get("name", "")).lower()
    if not name:
        return ""
    # An id in the name, else a family; only a UNIQUE match counts (a family is shared by
    # several descriptors, and a wrong guess would switch off the start for the right agent).
    for hits in (
        {h.id for h in HR.load() if h.id and h.id in name},
        {h.id for h in HR.load() if h.family and h.family in name},
    ):
        if len(hits) == 1:
            return hits.pop()
    return ""
