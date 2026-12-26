"""What git knows of commits that landed, each question asked once for all of them. An answer git
could not give is the reason, as text, or None: never an empty result."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import git as G

_MARK = "\x01"
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{12,64})")


def files_at(repo: Path, rev: str) -> list[str] | None:
    """Every file of ``rev``; None when git could not say."""
    return G.paths(repo, "ls-tree", "-r", "--name-only", rev)


@dataclass(frozen=True)
class Commit:
    parents: tuple[str, ...]
    #: path -> what the commit did to it, git's letter: A added, M changed, T its type, D removed.
    files: dict[str, str]


def commits(repo: Path, shas: list[str]) -> dict[str, Commit] | str:
    """What each commit changed against its first parent. A commit git does not know is left out;
    why git said nothing at all, as text."""
    r = G.run(
        repo, "log", "--no-walk", "--ignore-missing", "--diff-merges=first-parent",
        "--name-status", "--no-renames", f"--format={_MARK}%H %P", *shas, z=True,
    )  # fmt: skip
    if not r.ok:
        return r.err or "git log failed"
    out: dict[str, Commit] = {}
    words = iter((r.out_bytes or b"").decode("utf-8", "surrogateescape").split("\0"))
    files: dict[str, str] = {}
    for raw in words:
        # A commit's line or the kind of a change; the name after a kind is taken as it is,
        # whatever it holds.
        word = raw.lstrip("\n")
        if word.startswith(_MARK):
            sha, *parents = word[1:].split()
            files = {}
            out[sha] = Commit(tuple(parents), files)
        elif word:
            files[next(words)] = word
    return out


def first_parents(repo: Path, rev: str) -> dict[str, str] | None:
    """commit -> its first parent ("" for a root), for all of ``rev``'s history; None when git
    could not say."""
    r = G.run(repo, "rev-list", "--parents", rev, "--")
    if not r.ok:
        return None
    words = (line.split() for line in r.out.splitlines())
    return {w[0]: w[1] if len(w) > 1 else "" for w in words}


def reverted_on(repo: Path, base: str) -> set[str] | str:
    """The commits whose revert is on ``base`` and was not itself reverted there."""
    r = G.run(
        repo,
        "log",
        base,
        "--topo-order",
        "--grep=This reverts commit",
        f"--format={_MARK}%H%n%B",
        "--",
    )
    if not r.ok:
        return r.err or "git log failed"
    undone: set[str] = set()
    for part in r.out.split(_MARK)[
        1:
    ]:  # a commit before its ancestors, so a revert's own revert before it
        sha, _, text = part.partition("\n")
        if not any(sha.startswith(u) for u in undone):
            undone |= set(_REVERTS.findall(text))
    return undone
