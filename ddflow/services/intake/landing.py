"""What the repository says about the commits finished items recorded (PR-feature-evidence).

Asked once for all items, so the number of git processes does not grow with them: one for what
the commits changed, and for each base they landed on one each for which of them it holds, what it
holds now, and what was reverted on it; two more for a base that got a landing of several commits. An answer git could not give is `NOT_CHECKED` with the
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
NO_FILES = "commit changed none of its files"
MOVED = "path later removed or renamed"
NOT_CHECKED = "not checked"
#: ddflow's own records land beside the work and are rewritten all the time.
_RECORDS = ".ddflow/"


@dataclass
class Landing:
    label: str
    commit: str = ""
    #: The files the landing added, changed or removed.
    paths: list[str] = field(default_factory=list)
    #: Those it left there that the base no longer has.
    missing: list[str] = field(default_factory=list)
    why: str = ""


def commit_of(it: Item) -> str:
    """The commit recorded for the item: `ddflow correct ID --field sha` changes the first."""
    return it.merged_sha or it.landed_after


class _Base:
    """What one base answers about the landings on it, whose last commits git knows."""

    def __init__(self, repo: Path, name: str, pairs: list[tuple[Item, str]], known: dict) -> None:
        self.why, self.known = "", dict(known)
        shas = sorted({sha for _it, sha in pairs})
        missing = G.commits_missing_from(repo, shas, name)
        files = GL.files_at(repo, name) if missing is not None else None
        undone = GL.reverted_on(repo, name) if files is not None else ""
        if missing is None or files is None:
            self.why = f"git could not read the base {name}"
            return
        if isinstance(undone, str):
            self.why = undone
            return
        self.missing, self.files, self.undone = missing, frozenset(files), undone
        self.parts = self._ranges(repo, name, pairs)

    def _ranges(self, repo: Path, name: str, pairs: list[tuple[Item, str]]) -> dict[str, list[str]]:
        """item id -> the commits it landed as, oldest first, where a rebase or a fast-forward
        landed more than the last one; [] when they could not be told."""
        several = [
            (it, sha)
            for it, sha in pairs
            if it.landed_before
            and sha == it.landed_after  # else the range is another commit's
            and sha not in self.missing
            and it.landed_before not in (sha, *self.known[sha].parents)
        ]  # fmt: skip
        up = GL.first_parents(repo, name) if several else None
        out: dict[str, list[str]] = {}
        for it, sha in several:
            chain, at = [], sha
            while up and at and at != it.landed_before:
                chain.append(at)
                at = up.get(at, "")
            out[it.id] = chain[::-1] if at else []
        new = sorted({s for chain in out.values() for s in chain} - set(self.known))
        if new:
            more = GL.commits(repo, new)
            self.known |= {} if isinstance(more, str) else more
        return out

    def judge(self, it: Item, sha: str) -> Landing:
        if self.why:
            return Landing(NOT_CHECKED, sha, why=self.why)
        if sha in self.missing:
            return Landing(OFF_BASE, sha)
        parts = self.parts.get(it.id, [sha])
        if not parts or any(p not in self.known for p in parts):
            return Landing(NOT_CHECKED, sha, why="its range of commits could not be read")
        kept, dropped = self._outcome(it, parts)
        gone = [p for p in kept if p not in self.files]
        restored = [p for p in dropped if p in self.files]
        label = MOVED if gone else FOUND if kept or dropped else NO_FILES
        if restored or any(part.startswith(u) for part in parts for u in self.undone):
            label = REVERTED
        return Landing(label, sha, [*kept, *dropped], gone)

    def _outcome(self, it: Item, parts: list[str]) -> tuple[list[str], list[str]]:
        """(the item's files the landing left added or changed, those it removed). A file it both
        added and removed was never there for anybody else, and is neither."""
        steps: dict[str, list[str]] = {}
        for part in parts:
            for path, how in self.known[part].files.items():
                steps.setdefault(path, []).append(how)
        mine = {
            path: how
            for path, how in steps.items()
            if not path.startswith(_RECORDS)
            and any(inside(path, g) for g in it.landed_paths or ("**",))
        }
        kept = [p for p, how in mine.items() if how[-1] != "D"]
        return kept, [p for p, how in mine.items() if how[-1] == "D" and how[0] != "A"]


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
    known = GL.commits(repo, sorted({sha for _it, sha in todo}))
    if isinstance(known, str):
        return out | {it.id: Landing(NOT_CHECKED, sha, why=known) for it, sha in todo}
    by_base: dict[str, list[tuple[Item, str]]] = {}
    for it, sha in todo:
        whole = [s for s in known if s.startswith(sha)]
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
        base = _Base(repo, name, pairs, known)
        out |= {it.id: base.judge(it, sha) for it, sha in pairs}
    return out
