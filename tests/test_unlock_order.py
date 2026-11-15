"""`unlock`: the transitive unlock-count ordering key (FOC-hub-first).

A hub whose completion lets N open tasks start ranks ahead of a leaf when `[schedule].order`
selects `unlock`. The count is transitive, over the EFFECTIVE needs graph -- a task's own
`needs` plus its ancestors' (`inherited_deps`), closed transitively -- so a chain
``hub -> mid -> leaf`` credits the hub with the leaf too, and a phase-level edge propagates
to every task under it.

Closes FOC-hub-first: SE-mcp-budget unlocks 540 open tasks yet sat idle, because nothing
told `next` that a cheap hub beats a leaf.
"""

from __future__ import annotations

import time

from ddflow.config import Config
from ddflow.config_sections.schedule import ORDER_KEYS
from ddflow.core import schedule as S
from ddflow.core.model import fold
from ddflow.core.schedule import plan
from ddflow.core.schedule._filters import _unlock_counts


def _queue(log) -> None:
    A = log.append
    A("phase.added", "P", {"title": "p"})
    # ZHub unlocks three open tasks (Mid, then Deep1 and Deep2 through it); ALeaf unlocks none.
    A("task.added", "ZHub", {"parent": "P", "globs": ["hub/**"]})
    A("task.added", "ALeaf", {"parent": "P", "globs": ["leaf/**"]})
    A("task.added", "Mid", {"parent": "P", "globs": ["mid/**"], "needs": ["ZHub"]})
    A("task.added", "Deep1", {"parent": "P", "globs": ["deep1/**"], "needs": ["Mid"]})
    A("task.added", "Deep2", {"parent": "P", "globs": ["deep2/**"], "needs": ["Mid"]})


def _ready(log, **set_) -> list[str]:
    cfg = Config.load()
    cfg.schedule.max_parallel_tasks = 8
    for k, v in set_.items():
        setattr(cfg.schedule, k, v)
    return [i.id for i in plan(fold(log.read_all()), cfg, now=time.time(), agent="me").ready]


def test_unlock_is_registered_selectable_and_not_default():
    assert "unlock" in S.KEYS
    assert "unlock" in ORDER_KEYS
    assert "unlock" not in S.ORDER
    assert "unlock" not in Config.load().schedule.order


def test_unlock_counts_transitively(log):
    _queue(log)
    counts = _unlock_counts(fold(log.read_all()), Config.load())
    assert counts["ZHub"] == 3  # Mid, Deep1, Deep2
    assert counts["Mid"] == 2  # Deep1, Deep2
    assert counts.get("ALeaf", 0) == 0
    assert counts.get("Deep1", 0) == 0


def test_unlock_ranks_the_hub_ahead_of_a_leaf(log):
    _queue(log)
    # Default (id) order puts the leaf first; selecting `unlock` promotes the hub.
    assert _ready(log) == ["ALeaf", "ZHub"]
    assert _ready(log, order=["unlock", "id"]) == ["ZHub", "ALeaf"]


def test_unlock_absent_leaves_the_default_order_unchanged(log):
    _queue(log)
    assert _ready(log, order=list(Config.load().schedule.order)) == ["ALeaf", "ZHub"]
