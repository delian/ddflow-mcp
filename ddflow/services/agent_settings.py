"""Which files are a coding agent's settings: its hooks, its MCP servers, its permissions.

They decide what every agent of the project may do and what runs in its sessions, so an agent does
not change them by itself (operator decision D76f85e03b4; the home folder's too, Qb376089164).
ddflow writes them on its own, and a person edits them as they like. The list comes from the
harness descriptors: a new agent is guarded once it is described. Instructions, commands and
skills are not settings.

Ports and adapters: a service over `harnessreg`; its data file is read through `adapters.toml`,
and no new port is introduced.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from ..adapters import toml as TOML
from ..infra import paths
from . import harnessreg as HR


@cache
def _more() -> dict[str, tuple[str, ...]]:
    """`templates/agent_settings.toml`: what no descriptor names."""
    read = TOML.TomlLibIo().read(paths.templates_dir() / "agent_settings.toml")
    return {k: tuple(read[k]) for k in ("project", "home", "project_only")}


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
    return tuple(dict.fromkeys(p for p in (*out, *_more()["project"]) if p))


def absolute(path: Path) -> Path:
    """``path`` as it is spelt, from the root, with `..` folded and no link followed."""
    return Path(posixpath.normpath(Path(path).absolute()))


def record_of(root: Path) -> Path:
    """Where `agent_settings_record` keeps what is settled: not settings, and guarded with them."""
    return absolute(root) / ".ddflow" / "local" / "agent-settings-record.json"


def guarded(root: Path | None, home: Path | None) -> Guarded:
    """The settings of the project at ``root`` (None: outside any) and of ``home`` (None: only the
    project's)."""
    every = [*_below(root, _project()), *_below(home, _user())]
    own = (record_of(root),) if root else ()
    return Guarded(
        tuple(at for p, at in every if not p.endswith("/")) + own,
        tuple(at for p, at in every if p.endswith("/")),
    )


def _below(base: Path | None, names: Iterable[str]) -> list[tuple[str, Path]]:
    return [(p, absolute(base) / p) for p in names] if base else []


def _project() -> list[str]:
    return [p for p in _named() if not p.startswith("~/")]


def _user() -> list[str]:
    """What the home folder holds of it: the twins of the project's, and what lies only there."""
    twins = [p for p in _project() if "/" in p and p.startswith(".")]
    twins = [p for p in twins if p.split("/", 1)[0] not in _more()["project_only"]]
    return [*twins, *(p[2:] for p in _named() if p.startswith("~/")), *_more()["home"]]


def guards(path: Path, root: Path, home: Path) -> bool:
    """Whether ``path`` is one of these settings, under any name: a symlink to it counts."""
    return which(path, guarded(root, home)) is not None


def which(path: Path, known: Guarded) -> Path | None:
    """The guarded file ``path`` is, under any name, or the plugin directory it is or lies in."""
    spelt, real = absolute(path), path.resolve()
    for at in known.files:
        if spelt == at or real == at.resolve() or _same_file(path, at):
            return at
    for at in known.dirs:
        if at in (spelt, *spelt.parents) or at.resolve() in (real, *real.parents):
            return at
    return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:  # one of them is not there: no other name of the same file
        return False
