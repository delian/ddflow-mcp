"""Detect a repository's submodules and verify a tree's (CN-submodule-detect).

A submodule is declared in `.gitmodules` and tracked as a gitlink (mode 160000) in the
index; either alone is a finding. A fresh `git worktree add` leaves each submodule as an
EMPTY directory, and git run inside it answers for the PARENT repository: silent
mis-scoping. `problems` says which submodules of a tree are in that state, each with the
exact command that fixes it. Git is read through the git adapter; the `.git` pointer is
read from the files by `infra.paths.git_entry`.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from ..adapters import git_submodules as GS
from ..infra import paths as P


@dataclass(frozen=True)
class Submodule:
    path: str
    url: str = ""
    #: The commit the index records for it; "" when `.gitmodules` names a path nothing tracks.
    gitlink: str = ""
    #: Whether `.gitmodules` declares it.
    declared: bool = False


@dataclass(frozen=True)
class Problem:
    path: str
    #: ``uninitialised``, ``stray`` (files, but no repository), ``pointer`` or ``undeclared``.
    kind: str
    detail: str
    #: For ``stray``: the sibling path (relative to the tree) the files are moved aside to.
    aside: str = ""

    def text(self) -> str:
        return f"{self.path}: {self.detail}"

    def fix(self, tree: Path | str) -> str:
        """The exact next call, spelled for ``tree`` (paths shell-quoted, `--` before operands
        a leading dash could be read as an option)."""
        q = shlex.quote
        root = q(str(tree))
        init = f"git -C {root} submodule update --init --recursive"
        where = Path(tree) / self.path
        if self.kind == "pointer":
            return f"rm -- {q(str(where / '.git'))} && {init}"
        if self.kind == "stray":
            to = Path(tree) / self.aside if self.aside else _aside(where, set())
            return f"mv -- {q(str(where))} {q(str(to))} && {init}"
        if self.kind == "undeclared":
            return (
                f"git -C {root} submodule add -- <url> {q(self.path)}  "
                f"(or `git -C {root} rm --cached -- {q(self.path)}` to drop the gitlink)"
            )
        return init


def _aside(where: Path, taken: set[Path]) -> Path:
    """A free sibling name to move stray files to: `<name>.ddflow-stray`, `...2`, ... that is
    neither on disk nor a path of another submodule (``taken``). Ends: a directory holds
    finitely many names."""
    for n in count(1):
        cand = where.with_name(f"{where.name}.ddflow-stray{n if n > 1 else ''}")
        if cand not in taken and not (cand.exists() or cand.is_symlink()):
            return cand
    raise AssertionError("unreachable: count() does not end")


def detect(repo: Path | str) -> list[Submodule] | None:
    """The submodules of the work tree at ``repo`` (declared, tracked or both), by path; []
    for none; None when git could not tell (never read "could not tell" as "none")."""
    named, linked = GS.declared(repo), GS.gitlinks(repo)
    if named is None or linked is None:
        return None
    return [
        Submodule(p, named.get(p, ""), linked.get(p, ""), p in named)
        for p in sorted(set(named) | set(linked))
    ]


def _state(tree: Path, sub: Submodule, taken: set[Path]) -> Problem | None:
    where = tree / sub.path
    kind, _gitdir = P.git_entry(where)
    if kind == "none":
        if where.is_symlink() or (where.exists() and (not where.is_dir() or any(where.iterdir()))):
            return Problem(
                sub.path,
                "stray",
                "not initialised: the path holds files (or is not a directory) but no .git, so git "
                "there answers for the parent repository and `submodule update` refuses it",
                str(_aside(where, taken).relative_to(tree)),
            )
        return Problem(
            sub.path,
            "uninitialised",
            "not initialised: an empty directory, so git there answers for the parent repository",
        )
    if kind == "dangling":
        return Problem(
            sub.path, "pointer", "its .git pointer names no repository (missing or dangling)"
        )
    top, why = GS.toplevel(where)
    if why:
        return Problem(sub.path, "pointer", f"git cannot open it: {why}")
    if Path(top).resolve() != where.resolve():
        return Problem(
            sub.path, "pointer", f"git there answers for {top}, not for the submodule itself"
        )
    return None


def problems(tree: Path | str, subs: list[Submodule] | None) -> list[Problem]:
    """Every submodule of ``tree`` that is not safely initialised; [] when all are (or ``subs``
    is None: the caller says "could not tell" itself). A path `.gitmodules` names with no
    gitlink is ignored by git and not a problem."""
    tree = Path(tree)
    found: list[Problem] = []
    taken = {tree / s.path for s in subs or []}
    for sub in subs or []:
        if not sub.gitlink:
            continue
        if not sub.declared:
            found.append(Problem(sub.path, "undeclared", "a gitlink with no entry in .gitmodules"))
            continue
        bad = _state(tree, sub, taken)
        if bad is not None:
            found.append(bad)
    return found
