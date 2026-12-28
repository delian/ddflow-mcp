"""`ddflow doctor` on the MCP server: is it running code that is older than the code on disk?

A stdio server imports ddflow once, so after a checkout change it can serve old code
(B183a60f80a: `ddflow_claim` failed with a changed `Lease` for every lane for a week). Five
findings, all notes (the shim swaps its own worker, so none is a corrupt project):

* a running `ddflow-mcp` server that is not on the code on disk, or whose client holds tools that
  it breaks: what `ddflow upgrade --status` says of it, in the same words (`upgrade_live`);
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
from ...services import launchers as LA
from .. import upgrade_live as UL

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
        notes += UL.render(UL.servers(repo), quiet=True)  # the words of `ddflow upgrade`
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
