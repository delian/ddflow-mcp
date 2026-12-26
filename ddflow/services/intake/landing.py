"""What the repository says about the commits finished items recorded (PR-feature-evidence).

Asked once for all items, so the number of git processes does not grow with them: one for what
the commits changed, and for each base they landed on one each for which of them it holds, what it
holds now, and what was reverted on it. An answer git could not give is `NOT_CHECKED` with the
reason, never a guess. None of this says that the work does what was asked.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ...adapters import git as G
from ...adapters import git_landed as GL
from ...core.globs import inside
from ...core.records import Item

FOUND = "landing evidence found"
NO_COMMIT = "no commit recorded"
OFF_BASE = "commit not on base"
REVERTED = "later reverted"
MOVED = "path later removed or renamed"
NOT_CHECKED = "not checked"
#: ddflow's own records land beside the work and are rewritten all the time.
_RECORDS = ".ddflow/"


@dataclass
class Landing:
    label: str
    commit: str = ""
    #: The files the commit left changed or added.
    paths: list[str] = field(default_factory=list)
    #: Those of them the base no longer has.
    missing: list[str] = field(default_factory=list)
    why: str = ""


def commit_of(it: Item) -> str:
    return it.merged_sha or it.landed_after


class _Base:
    """What one base answers about ``shas``, all of them commits git knows."""

    def __init__(self, repo: Path, name: str, shas: list[str]) -> None:
        self.why = ""
        missing = G.commits_missing_from(repo, shas, name)
        files = GL.files_at(repo, name) if missing is not None else None
        undone = GL.reverted_on(repo, name) if files is not None else ""
        if missing is None or files is None:
            self.why = f"git could not read the base {name}"
        elif isinstance(undone, str):
            self.why = undone
        else:
            self.missing, self.files, self.undone = missing, frozenset(files), undone

    def judge(self, it: Item, sha: str, changed: list[str]) -> Landing:
        if self.why:
            return Landing(NOT_CHECKED, sha, why=self.why)
        mine = [
            p
            for p in changed
            if not p.startswith(_RECORDS) and any(inside(p, g) for g in it.landed_paths or ("**",))
        ]
        gone = [p for p in mine if p not in self.files]
        label = FOUND
        if sha in self.missing:
            label = OFF_BASE
        elif not mine:
            return Landing(NOT_CHECKED, sha, why="the commit changed none of the item's files")
        elif any(sha.startswith(u) for u in self.undone):
            label = REVERTED
        elif gone:
            label = MOVED
        return Landing(label, sha, mine, gone)


def evidence(
    repo: Path, items: Iterable[Item], default_base: Callable[[], str], limit: int
) -> dict[str, Landing]:
    """item id -> what is known of its landing, for finished ``items``. At most ``limit`` commits
    are looked up; the rest are `NOT_CHECKED` and say so."""
    out: dict[str, Landing] = {}
    todo: list[tuple[Item, str]] = []
    for it in items:
        sha = commit_of(it)
        if not sha:
            out[it.id] = Landing(NO_COMMIT)
        elif len(todo) >= limit:
            out[it.id] = Landing(NOT_CHECKED, sha, why=f"over [intake].landing_items = {limit}")
        else:
            todo.append((it, sha))
    if not todo:
        return out
    changed = GL.files_changed(repo, sorted({sha for _it, sha in todo}))
    if isinstance(changed, str):
        return out | {it.id: Landing(NOT_CHECKED, sha, why=changed) for it, sha in todo}
    by_base: dict[str, list[tuple[Item, str]]] = {}
    for it, sha in todo:
        whole = [s for s in changed if s.startswith(sha)]
        if len(whole) != 1:
            why = (
                "its commit is not in this repository"
                if not whole
                else "its commit id is too short"
            )
            out[it.id] = Landing(NOT_CHECKED, sha, why=why)
        else:
            by_base.setdefault(it.base or default_base(), []).append((it, whole[0]))
    for name, pairs in by_base.items():
        base = _Base(repo, name, sorted({sha for _it, sha in pairs}))
        out |= {it.id: base.judge(it, sha, changed[sha]) for it, sha in pairs}
    return out
