"""At which landing did a failing test start to fail? Asked of main's own commits.

The operator's answer Q0e487cdecb. The commits of main exist, so nothing has to be built: for each
failing test a binary search over the waiting landings finds the first one it fails at. The landings
before the earliest of those are cleared, for main passed these tests with all of them in. The landing
found is guilty only when its own parent commit still passes: otherwise a commit nobody asked a run for
broke it, and nobody is blamed. Every later landing waits for the next run, which tests it on a main
without the failure. A test that does not exist yet does not fail there.

Every step that blames or clears is seen twice. Ports: git through `infra.worktree`, scratch trees
through `ci.scratch`, the test runs through `alone.Look`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .alone import Look, Seen, Spent

#: ``tree_of(commit)``: a scratch checkout, ``(tree or None, why not)``.
TreeOf = Callable[[str], AbstractContextManager[tuple[Path | None, Any]]]


class _Lost(Exception):
    """The search cannot say; the text is why."""


@dataclass(frozen=True)
class Walk:
    """What the walk found. ``guilty`` holds positions of landings, ``cleared`` counts the landings
    from the oldest on that main passed with, ``why`` says it in words. ``decided`` False: it could not
    tell, and nobody is blamed or cleared."""

    decided: bool
    why: str
    guilty: tuple[int, ...] = ()
    cleared: int = 0
    #: Runs that gave no answer: ``(commit, reason)``.
    lost: tuple[tuple[str, str], ...] = ()


@dataclass
class _Main:
    """The waiting landings on main, oldest first, and what was seen at each. Position -1 is the
    commit before the oldest."""

    head: str  #: the commit the whole suite failed at
    shas: Sequence[str]
    failing: tuple[str, ...]
    look: Look
    tree_of: TreeOf
    seen: dict[int, Seen] = field(default_factory=dict)
    lost: list[tuple[str, str]] = field(default_factory=list)

    def commit(self, at: int) -> str:
        return self.shas[at] if at >= 0 else f"{self.shas[0]}^"

    def run(self, commit: str, ids: Sequence[str]) -> Seen:
        with self.tree_of(commit) as (tree, why):
            got = (
                self.look(tree, ids)
                if tree is not None
                else Seen(why=str(why) or "no tree could be made")
            )
        if got.why:
            self.lost.append((commit, got.why))
            raise _Lost(f"the tests could not be run at {commit[:12]}: {got.why}")
        return got

    def fails(self, at: int, one: str) -> bool:
        if at not in self.seen:
            self.seen[at] = self.run(self.commit(at), self.failing)
        return one in self.seen[at].failed

    def first_failure(self, one: str) -> int:
        """The position ``one`` first fails at; one past the last when it fails at none of them."""
        good, bad = -1, len(self.shas)
        if self.fails(good, one):
            raise _Lost(f"{one} already fails before the oldest waiting merge")
        if not self.fails(bad - 1, one):
            return bad
        bad -= 1
        while bad - good > 1:
            mid = (good + bad) // 2
            good, bad = (good, mid) if self.fails(mid, one) else (mid, bad)
        return bad

    def confirm(self, at: int, one: str) -> bool:
        """Whether landing ``at`` itself broke ``one``: it fails there again, alone, and passes
        twice at the parent commit. False when the parent fails too. `_Lost` when a result does not
        repeat. At one past the last landing the tested commit takes its place, and no landing broke
        it."""
        if at == len(self.shas):
            return self._broken_after_all(one)
        if one not in self.run(self.commit(at), [one]).failed:
            raise _Lost(f"{one} did not fail again at {self.commit(at)[:12]}")
        parent = [one in self.run(f"{self.commit(at)}^", [one]).failed for _ in range(2)]
        if parent[0] != parent[1]:
            raise _Lost(f"{one} did not repeat before {self.commit(at)[:12]}")
        return not parent[0]

    def _broken_after_all(self, one: str) -> bool:
        """Nothing here broke ``one``, when it still fails at the tested commit and passes again at
        the newest landing. A failure that comes and goes shows neither: `_Lost`."""
        last = self.shas[-1]
        if last == self.head or one not in self.run(self.head, [one]).failed:
            raise _Lost(f"{one} failed in the whole suite and passes now at {self.head[:12]}")
        if one in self.run(last, [one]).failed:
            raise _Lost(f"{one} did not repeat at {last[:12]}")
        return False


def walk(
    head: str, shas: Sequence[str], failing: Sequence[str], look: Look, tree_of: TreeOf
) -> Walk:
    """Where in ``shas`` (the waiting landings on the first-parent line of ``head``, oldest first)
    each of ``failing`` starts to fail."""
    if not failing:
        return Walk(False, "the whole suite failed and no failing test is known")
    main = _Main(head, shas, tuple(failing), look, tree_of)
    try:
        starts = {one: main.first_failure(one) for one in main.failing}
        blamed = {one: main.confirm(at, one) for one, at in starts.items()}
    except _Lost as lost:
        return Walk(False, str(lost), lost=tuple(main.lost))
    except Spent as spent:
        why = f"{spent} ([ci].full_suite_probe_max) before every failing test was placed"
        return Walk(False, why, lost=tuple(main.lost))
    guilty = tuple(sorted({at for one, at in starts.items() if blamed[one]}))
    said = [
        f"{one} starts to fail at {main.commit(at)[:12]}"
        if blamed[one]
        else f"{one} was broken by a commit no waiting merge brought"
        for one, at in starts.items()
    ]
    return Walk(True, "; ".join(said), guilty, min(starts.values()), tuple(main.lost))
