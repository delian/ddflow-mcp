"""What git knows of commits that landed, each question asked once for all of them. An answer git
could not give is the reason, as text, or None: never an empty result."""

from __future__ import annotations

import re
from pathlib import Path

from . import git as G

_MARK = "\x01"
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{12,64})")


def files_at(repo: Path, rev: str) -> list[str] | None:
    """Every file of ``rev``; None when git could not say."""
    return G.paths(repo, "ls-tree", "-r", "--name-only", rev)


def files_changed(repo: Path, shas: list[str]) -> dict[str, list[str]] | str:
    """The files each commit added or changed against its first parent. A commit git does not know
    is left out; why git said nothing at all, as text."""
    r = G.run(
        repo, "log", "--no-walk", "--ignore-missing", "--diff-merges=first-parent", "--name-only",
        "--no-renames", "--diff-filter=d", f"--format={_MARK}%H", *shas, z=True,
    )  # fmt: skip
    if not r.ok:
        return r.err or "git log failed"
    out: dict[str, list[str]] = {}
    for part in (r.out_bytes or b"").decode("utf-8", "surrogateescape").split(_MARK)[1:]:
        head, _, rest = part.partition("\0")
        # One newline of git's own stands between the commit and its first path; any other
        # belongs to a name.
        out[head.strip()] = [n for n in rest.removeprefix("\n").split("\0") if n]
    return out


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
