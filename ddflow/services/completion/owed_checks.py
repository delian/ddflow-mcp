"""Which checks an item's pipeline still owes, for `ddflow merge` (D-merge-refuses-unrun-checks)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ...config import Config
from ...core.model import State
from .. import chore as CO
from .. import gates as G
from ._changed import changed_paths
from .rules import _unsettled


def unsettled_checks(
    state: State,
    cfg: Config,
    item_id: str,
    repo: Path,
    checks: Iterable[str],
    *,
    cache: dict | None = None,
) -> list[str]:
    """Which of the gates ``checks`` ``item_id`` still owes, by the rule `rules.verdict` has for a
    required gate: the actual diff picks the pipeline, and a chore's recorded skip, an accepted
    baseline-red partial and a partial the scheduled whole-suite run settles are not owed."""
    it = state.items[item_id]
    paths = changed_paths(repo, it, cache=cache)
    s = G.status(state, cfg, item_id, G.load_gates(repo, cfg), diff=lambda: paths, repo=repo)
    excused, _chore, _why = CO.judge(state, cfg, it, paths)
    return _unsettled(cfg, it, excused, s, checks, state)
