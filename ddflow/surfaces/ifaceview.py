"""`ifacelive.view`, loaded at its first use: it brings the MCP server, which the command line and the
declarations may not import at their start. The command line (`commands.setup`) and the MCP tools
(`tools._common`) register it with `api.upgrade_live` (SU-upgrade-class, SU-upgrade-say)."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any


def client_view(repo: Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    @cache
    def view() -> Callable[[dict[str, Any]], dict[str, Any]]:
        # By name, not `import`: the MCP server imports the tool declarations that import this
        # module (a cycle; `startcost_texts` does the same).
        return importlib.import_module("ddflow.surfaces.ifacelive").view(repo)

    def judge(held: dict[str, Any]) -> dict[str, Any]:
        return view()(held)

    return judge
