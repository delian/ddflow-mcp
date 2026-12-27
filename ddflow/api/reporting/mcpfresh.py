"""`ddflow doctor` on the MCP server: is it running code that is older than the code on disk?

A stdio server imports ddflow once, so after a checkout change it can serve old code
(B183a60f80a: `ddflow_claim` failed with a changed `Lease` for every lane for a week). Six
findings, all notes (the shim swaps its own worker, so none is a corrupt project):

* a running `ddflow-mcp` shim whose worker started on source that has since changed (the
  shim registers it in `.ddflow/local/mcp-servers/`, `mcpshim.stale`), with the remedy;
* a running shim whose OWN code has since changed: a worker swap does not replace the shim, so
  only a restart of the agent (or a reconnect) runs the new one;
* an agent config whose ddflow entry starts the in-process `ddflow.surfaces.mcp`, which never
  notices a change: it should start the `ddflow-mcp` shim;
* an agent config whose entry somebody wrote with `-m` or `-c` and no `-P` (`launchers.runs_cwd_code`; the
  line `adopt` wrote is `launchers.check_mcp`'s finding, which `ddflow upgrade` can repair);
* the `ddflow-mcp` script missing from this Python environment (an install older than the
  entry point: `uv sync` or a reinstall adds it);
* a client that was told in several sessions that the tools changed and never listed them again,
  although the client table says that it does (`mcpshim.observe`).

Reads only. Never raises: a courtesy.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ...adapters import fs as _fs
from ...config import Config
from ...mcpshim import observe as OB
from ...mcpshim import stale as ST
from ...services import launchers as LA

SCRIPT = "ddflow-mcp"
LEGACY_MODULE = "ddflow.surfaces.mcp"


def _args(entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        return []
    cmd, args = entry.get("command"), entry.get("args")
    out = [str(a) for a in cmd] if isinstance(cmd, list) else (str(cmd).split() if cmd else [])
    return out + ([str(a) for a in args] if isinstance(args, list) else [])


def _legacy_entries(repo: Path) -> list[str]:
    """Agent configs whose `ddflow` server runs `python -m ddflow.surfaces.mcp`."""
    return [rel for rel, entry in LA.mcp_entries(repo) if LEGACY_MODULE in _args(entry)]


def _script_installed() -> bool:
    """Is the entry script beside this interpreter or on PATH (an install older than the
    entry point has neither)?"""
    return (Path(sys.executable).parent / SCRIPT).is_file() or _fs.which(SCRIPT) is not None


def _stale_servers(repo: Path) -> list[dict[str, Any]]:
    """The records of the running shims whose worker's source has changed since it started. (A
    record with no `shim` was written by a ddflow whose stamp cannot be compared.)"""
    return [
        r
        for r in ST.records(repo)
        if "shim" in r and ST.stamp(ST.scan(r["src_root"])) != r["stamp"]
    ]


def _stale_shims(repo: Path) -> list[dict[str, Any]]:
    """The records of the running shims whose own code is not the code on disk."""
    return [
        r for r in ST.records(repo) if ST.stamp(ST.own_scan(r["src_root"])) != r.get("shim", "")
    ]


def _silent_clients(repo: Path) -> list[str]:
    """A line per client that goes against the table row that vouches for it."""
    mcp = Config.load(repo).mcp
    rows = OB.read(repo, max_rows=mcp.observe_cache_rows, max_age_days=mcp.observe_cache_days)
    found = OB.contradictions(rows, max(1, mcp.observe_silent_sessions))
    out = [
        f"MCP client {s.name} {s.version} was told in {s.silent} sessions that the tool list "
        "changed and did not list it again, though ddflow's client table says that it does: "
        "after an upgrade its tools may be old until the agent is restarted, and the table row "
        "may be out of date (report it as a ddflow defect)"
        for s in found[: OB.SHOWN]
    ]
    if len(found) > OB.SHOWN:
        out.append(f"+{len(found) - OB.SHOWN} more MCP client(s) did not list their tools again")
    return out


def _doctor_notes(repo: Path) -> list[str]:
    notes: list[str] = []
    try:
        for rec in _stale_servers(repo):
            how = (
                "it swaps its worker to the new code on the next request"
                if rec.get("swap")
                else "its swap is off ([mcp].on_upgrade = off): reconnect the MCP server"
            )
            notes.append(
                f"MCP server (pid {rec['pid']}) runs a worker started on ddflow source that has "
                f"changed since: {how}"
            )
        for rec in _stale_shims(repo):
            why = f"; it could not restart itself: {rec['refused']}" if rec.get("refused") else ""
            notes.append(
                f"MCP shim (pid {rec['pid']}) runs its own code from before a change on disk, which "
                f"a worker swap does not replace: restart your agent (or reconnect the MCP server){why}"
            )
        for rel in _legacy_entries(repo):
            notes.append(
                f"the ddflow MCP entry in {rel} starts `python -m {LEGACY_MODULE}`, which keeps "
                f"running the code it imported and never notices a change: start `{SCRIPT}` "
                f"(`python -P -m ddflow.mcpshim.shim --repo <path>`) instead and reconnect"
            )
        for rel in LA.cwd_code_by_hand(repo):
            notes.append(
                f"the ddflow MCP entry in {rel} starts Python with the agent's folder first on "
                "its path, so a `ddflow` lying there runs, in a worktree of ddflow a branch's "
                "unmerged code: add `-P` before `-m` or `-c`, which is right whatever the line "
                "runs (or let `ddflow adopt` write the standard entry), and reconnect"
            )
        if not _script_installed():
            notes.append(
                f"`{SCRIPT}` is not installed in this Python environment: "
                "`uv sync` (or reinstall ddflow) adds the entry point from pyproject"
            )
        notes += _silent_clients(repo)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return notes
