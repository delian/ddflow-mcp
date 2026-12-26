"""Which worktree a file lies in, and whether the caller may write it there (B1704d29093).

Claude runs a subagent's hooks in the folder of the session that started it, so the folder a hook
runs in does not say which lane is writing. The file does: a path in a worktree is judged by the
live lease on THAT worktree. A caller known by name, or by the worktree they stand in, must hold
it. Of any other the lease's globs are asked alone, and the answer says that the session's callers
cannot be told apart.

This machine's own folder, `.ddflow/local/`, is free for everyone; the config files in it are
`forbidden_config`'s. A path in no worktree is left to the caller's own judgement
(`lanehooks_check.verdict`), as before.

Ports and adapters: a service; the leases come from the validated snapshot (`core.leasesnap`), the
time from the caller's `Clock` port, and no new port is introduced.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...core import leasesnap as hooksnap
from ...infra import worktree as W

LOCAL = ".ddflow/local"
TREES = ".ddflow/worktrees"


@dataclass(frozen=True)
class Place:
    """A file in a worktree: the tree's folder, the path in it, and the live lease on the tree
    (None: nobody holds one), with the item it is of."""

    tree: Path
    rel: str
    item: str
    lease: dict[str, Any] | None


@dataclass
class Judged:
    #: The paths in no worktree: the caller judges them.
    rest: list[str] = field(default_factory=list)
    refused: str = ""
    note: str = ""


def _under(real: Path, root: Path) -> str | None:
    """``real`` relative to ``root`` ("." for the folder itself), None when it is outside."""
    return real.relative_to(root).as_posix() if real.is_relative_to(root) else None


def _live(lease: dict[str, Any], grace_s: float, now: float) -> bool:
    return now - float(lease.get("renewed_at", 0)) <= int(lease.get("ttl_s", 0)) + grace_s


def place(repo: Path, real: Path, snap: Any, now: float) -> Place | None:
    """Where ``real`` (a resolved path) lies: the innermost worktree a lease names, else a folder of
    ddflow's own worktrees; None when it is in neither."""
    found: Place | None = None
    for item, lease in snap.leases.items():
        if not lease.get("worktree"):
            continue
        tree = W.load_path(repo, lease["worktree"]).resolve()
        rel = _under(real, tree)
        if rel is None or (found and len(found.tree.parts) >= len(tree.parts)):
            continue
        found = Place(tree, rel, item, lease if _live(lease, snap.grace_s, now) else None)
    if found is not None:
        return found
    trees = Path(repo).resolve() / TREES
    inside = _under(real, trees)
    if inside is None or inside == ".":
        return None
    name, _, rel = inside.partition("/")
    return Place(trees / name, rel or ".", name, None)


@dataclass(frozen=True)
class _Caller:
    agent: str
    #: Whether ``agent`` is who writes: a name given, or the holder of the tree they stand in.
    known: bool
    #: Whether they stand in a worktree nobody holds.
    adrift: bool = False


def _caller(repo: Path, agent: str, named: bool, here: Path, snap: Any, now: float) -> _Caller:
    """Who writes. One who gave no name but stands in a worktree is the lane that holds it, or, where
    nobody does, no lane at all: either way not the lane of another tree."""
    if named:
        return _Caller(agent, True)
    stands = place(repo, here, snap, now)
    if stands is None:
        return _Caller(agent, False)
    if stands.lease is None:
        return _Caller(agent, True, adrift=True)
    return _Caller(str(stands.lease.get("holder", "")), True)


def judge(
    repo: Path,
    agent: str,
    paths: list[str],
    cwd: Path,
    now: float,
    *,
    named: bool,
    covered: Callable[[dict[str, Any], str, str, str], str],
) -> Judged:
    """Judge each of ``paths`` that lies in a worktree; the others come back in ``rest``.
    ``covered(lease, item, raw, rel)`` says why a lease does not cover a file, or "". Leases that
    cannot be read judge nothing here: ``rest`` is then every path, for the caller to say so."""
    out = Judged()
    snap = hooksnap.read(repo)
    if snap.status != hooksnap.OK:
        out.rest = list(paths)
        return out
    here = Path(cwd).resolve()
    local = Path(repo).resolve() / LOCAL
    who = _caller(repo, agent, named, here, snap, now)
    for raw in paths:
        real = (here / raw).resolve()
        if _under(real, local) is not None:
            continue
        at = place(repo, real, snap, now)
        if at is None:
            out.rest.append(raw)
            continue
        lease = at.lease or _own_without_a_tree(snap, who, now)
        out.refused = _why_not(at, lease, who, snap, now) or covered(
            lease or {}, at.item, raw, at.rel
        )
        if out.refused:
            return out
        if not who.known:
            out.note = (
                f"allowed by the lease of {at.item} ({(lease or {}).get('holder')}): the callers of "
                "this session cannot be told apart, so whether this one is that lane is not checked"
            )
    return out


def _own_without_a_tree(snap: Any, who: _Caller, now: float) -> dict[str, Any] | None:
    """The live lease of a known caller that names no worktree: its holder may work in a tree of its
    own making, which no lease speaks for."""
    mine = snap.live_for(who.agent, now) if who.known else []
    return next((lease for lease in mine if not lease.get("worktree")), None)


def _why_not(at: Place, lease: dict[str, Any] | None, who: _Caller, snap: Any, now: float) -> str:
    if who.known and (who.adrift or not snap.live_for(who.agent, now)):
        whose = f" ({at.rel} lies in the worktree of {at.item})"
        return f"lane {who.agent} holds no live lease: stop; do not write any file{whose}"
    lane = f"lane {who.agent}: " if who.known else ""
    if lease is None:
        return (
            f"{lane}{at.rel} lies in the worktree of {at.item}, on which there is no live lease: "
            f"`ddflow claim {at.item}` (or its holder's `ddflow heartbeat {at.item}`) first"
        )
    if who.known and lease.get("holder") != who.agent:
        return (
            f"{lane}{at.rel} lies in the worktree of {at.item}, which {lease.get('holder')} holds"
        )
    return ""
