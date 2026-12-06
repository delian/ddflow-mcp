"""`ddflow doctor` on the MCP server: is it running code that is older than the code on disk?

A stdio server imports ddflow once, so after a checkout change it can serve old code
(B183a60f80a: `ddflow_claim` failed with a changed `Lease` for every lane for a week). Three
findings, all notes (the shim swaps its own worker, so none is a corrupt project):

* a running `ddflow-mcp` shim whose worker started on source that has since changed (the
  shim registers it in `.ddflow/local/mcp-servers/`, `mcpshim.stale`), with the remedy;
* an agent config whose ddflow entry starts the in-process `ddflow.surfaces.mcp`, which never
  notices a change: it should start the `ddflow-mcp` shim;
* the `ddflow-mcp` script missing from this Python environment (an install older than the
  entry point: `uv sync` or a reinstall adds it).

Reads only. Never raises: a courtesy.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from ..adapters import fs as _fs
from ..infra.fsio import Unreadable, read_json
from ..mcpshim import stale as ST
from .adopt import AGENT_TARGETS, get_server

SCRIPT = "ddflow-mcp"
LEGACY_MODULE = "ddflow.surfaces.mcp"


def _args(entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        return []
    cmd, args = entry.get("command"), entry.get("args")
    out = [str(a) for a in cmd] if isinstance(cmd, list) else []
    return out + ([str(a) for a in args] if isinstance(args, list) else [])


def legacy_entries(repo: Path) -> list[str]:
    """Agent configs whose `ddflow` server runs `python -m ddflow.surfaces.mcp`."""
    out: list[str] = []
    for rel in dict.fromkeys(t.config for t in AGENT_TARGETS.values() if t.config):
        target = next(t for t in AGENT_TARGETS.values() if t.config == rel)
        data = read_json(Path(repo) / rel)
        if isinstance(data, Unreadable):
            continue
        try:
            entry = get_server(data, target.shape, "ddflow")
        except (ValueError, AttributeError):
            continue
        if LEGACY_MODULE in _args(entry):
            out.append(rel)
    return out


def script_installed() -> bool:
    beside = Path(sys.executable).parent / SCRIPT
    return os.access(beside, os.X_OK) or _fs.which(SCRIPT) is not None


def stale_servers(repo: Path) -> list[dict[str, Any]]:
    """The records of the running shims whose worker's source has changed since it started."""
    return [r for r in ST.records(repo) if ST.stamp(ST.scan(r["src_root"])) != r["stamp"]]


def doctor_notes(repo: Path) -> list[str]:
    notes: list[str] = []
    try:
        for rec in stale_servers(repo):
            how = (
                "it swaps its worker to the new code on the next tool call"
                if rec.get("swap")
                else "its swap is off ([mcp].on_upgrade = off): reconnect the MCP server"
            )
            notes.append(
                f"MCP server (pid {rec['pid']}) runs a worker started on ddflow source that has "
                f"changed since: {how}"
            )
        for rel in legacy_entries(repo):
            notes.append(
                f"the ddflow MCP entry in {rel} starts `python -m {LEGACY_MODULE}`, which keeps "
                f"running the code it imported and never notices a change: start `{SCRIPT}` "
                f"(`python -m ddflow.mcpshim.shim --repo <path>`) instead and reconnect"
            )
        if not script_installed():
            notes.append(
                f"`{SCRIPT}` is not installed in this Python environment ({sys.executable}): "
                "`uv sync` (or reinstall ddflow) adds the entry point from pyproject"
            )
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return notes
