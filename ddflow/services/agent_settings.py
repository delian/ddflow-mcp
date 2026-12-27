"""Which files are a coding agent's settings: its hooks, its MCP servers, its permissions.

They decide what every agent of the project may do and what runs in its sessions, so an agent does
not change them by itself (operator decision D76f85e03b4; the home folder's too, Qb376089164).
ddflow writes them on its own, and a person edits them as they like. The list comes from the
harness descriptors: a new agent is guarded once it is described. Instructions, commands and
skills are not settings.

Ports and adapters: a service over `harnessreg`; no new port.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from . import harnessreg as HR

#: Settings no descriptor names: a user-level file kept elsewhere than its project twin.
_HOME_ONLY = (".claude.json", ".config/opencode/opencode.json", ".config/kilo/kilo.json")
#: Directories whose project twin is the forge's or an editor's, or ddflow's: not in the home.
_PROJECT_ONLY = (".github", ".vscode", ".ddflow")


@dataclass(frozen=True)
class Guarded:
    """The settings of one project and one home, as absolute paths (each as it is spelt)."""

    files: tuple[Path, ...]
    #: Directories whose every file is loaded and run: an agent's plugins.
    dirs: tuple[Path, ...]


@cache
def _named() -> tuple[str, ...]:
    """Every settings path of every descriptor; a directory ends in `/`."""
    out: list[str] = []
    for h in HR.load():
        out += [h.hooks.file if h.hooks else ""]
        out += [h.mcp.path or "", h.mcp.approve_file or ""] if h.mcp else []
    local = [f"{p.removesuffix('.json')}.local.json" for p in out if p.endswith("/settings.json")]
    return tuple(dict.fromkeys(p for p in (*out, *local) if p))


def guarded(root: Path, home: Path) -> Guarded:
    root, home = Path(os.path.abspath(root)), Path(os.path.abspath(home))
    project = [p for p in _named() if not p.startswith("~/")]
    user = [p for p in project if "/" in p and p.startswith(".")]
    user = [p for p in user if p.split("/", 1)[0] not in _PROJECT_ONLY]
    user += [p[2:] for p in _named() if p.startswith("~/")] + list(_HOME_ONLY)
    every = [(p, root / p) for p in project] + [(p, home / p) for p in user]
    return Guarded(
        tuple(at for p, at in every if not p.endswith("/")),
        tuple(at for p, at in every if p.endswith("/")),
    )


def guards(path: Path, root: Path, home: Path) -> bool:
    """Whether ``path`` is one of these settings, under any name: a symlink to it counts."""
    return which(path, guarded(root, home)) is not None


def which(path: Path, known: Guarded) -> Path | None:
    """The guarded file ``path`` is, under any name, or the plugin directory it lies in."""
    spelt, real = Path(os.path.abspath(path)), path.resolve()
    for at in known.files:
        if spelt == at or real == at.resolve() or _same_file(path, at):
            return at
    for at in known.dirs:
        if at in spelt.parents or at.resolve() in real.parents:
            return at
    return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:  # one of them is not there: no other name of the same file
        return False
