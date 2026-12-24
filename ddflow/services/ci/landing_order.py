"""The order in which merges landed on the base branch (B58aa26bce9).

The member search checks out a prefix of its members as "the base as it stood then". That is only
true when the members are in landing order. The time of a request says nothing about it: requests
rebuilt from the gates all carry one time. So the order is read from the first-parent history of the
tested head, and a merge that cannot be placed there is said, never guessed.

Ports: git through `infra.worktree`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...infra import worktree as W


@dataclass(frozen=True)
class Landing:
    """One commit of the first-parent line, and the requests it landed."""

    sha: str
    requests: tuple[Any, ...]


def landings(repo: Path, head: str, requests: Sequence[Any]) -> tuple[list[Landing], list[Any]]:
    """``(landings oldest first, the requests that have no place)`` for ``requests`` (each with a
    ``sha``) in the first-parent history of ``head``. A commit that came in through a side branch is
    placed at the first-parent commit that brought it in."""
    line = W.git(repo, "rev-list", "--first-parent", "--reverse", head)
    place = {sha: n for n, sha in enumerate(line.out.split())} if line.ok else {}
    found: dict[str, list[Any]] = {}
    lost: list[Any] = []
    for request in requests:
        full = W.rev(repo, f"{request.sha}^{{commit}}") or ""
        at = full if full in place else _brought_in(repo, head, full, place)
        (found.setdefault(at, []) if at else lost).append(request)
    return [Landing(s, tuple(found[s])) for s in sorted(found, key=place.__getitem__)], lost


def _brought_in(repo: Path, head: str, sha: str, place: dict[str, int]) -> str:
    """The first-parent commit of ``head`` that brought ``sha`` in, "" when none did."""
    if not sha or not place:
        return ""
    path = W.git(repo, "rev-list", "--first-parent", "--ancestry-path", f"{sha}..{head}")
    after = [s for s in path.out.split() if s in place] if path.ok else []
    return min(after, key=place.__getitem__) if after else ""


def out_of_line(repo: Path, base: str, shas: Sequence[str]) -> str:
    """The first of ``shas`` that is not a later commit holding the one before it (``base`` for the
    first), "" when each is: then checking one out really gives the base with all the earlier ones.
    The same commit twice is refused too: two members that are one commit cannot be told apart
    (`landings` makes them one)."""
    before = base
    for sha in shas:
        if sha == before or not W.git(repo, "merge-base", "--is-ancestor", before, sha).ok:
            return sha
        before = sha
    return ""
