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

from ddflow.adapters.schedule_keys import DEFAULT_ORDER
from ddflow.config import Config
from ddflow.config_sections.schedule import ORDER_KEYS
from ddflow.core import schedule as S
from ddflow.core.model import fold
from ddflow.core.schedule import plan
from ddflow.core.schedule._filters import _unlock_counts


def _ready(log, **set_) -> list[str]:
    cfg = Config.load()
    cfg.schedule.max_parallel_tasks = 8
    for k, v in set_.items():
        setattr(cfg.schedule, k, v)
    return [i.id for i in plan(fold(log.read_all()), cfg, now=time.time(), agent="me").ready]


def _chain(log) -> None:
    A = log.append
    A("phase.added", "P", {"title": "p"})
    # ZHub unlocks three open tasks (Mid, then Deep1 and Deep2 through it); ALeaf unlocks none.
    A("task.added", "ZHub", {"parent": "P", "globs": ["hub/**"]})
    A("task.added", "ALeaf", {"parent": "P", "globs": ["leaf/**"]})
    A("task.added", "Mid", {"parent": "P", "globs": ["mid/**"], "needs": ["ZHub"]})
    A("task.added", "Deep1", {"parent": "P", "globs": ["deep1/**"], "needs": ["Mid"]})
    A("task.added", "Deep2", {"parent": "P", "globs": ["deep2/**"], "needs": ["Mid"]})


def test_unlock_is_registered_selectable_and_not_default():
    assert "unlock" in S.KEYS
    assert "unlock" in ORDER_KEYS
    assert "unlock" not in S.ORDER
    # The SHIPPED default is immune to any ambient local config (`[schedule].order`): it is
    # the pinned constant, never `Config.load()`'s possibly-overridden value.
    assert "unlock" not in DEFAULT_ORDER


def test_unlock_counts_transitively(log):
    _chain(log)
    counts = _unlock_counts(fold(log.read_all()), Config.load())
    assert counts["ZHub"] == 3  # Mid, Deep1, Deep2
    assert counts["Mid"] == 2  # Deep1, Deep2
    assert counts.get("ALeaf", 0) == 0
    assert counts.get("Deep1", 0) == 0


def test_unlock_counts_inherited_phase_needs(log):
    # A phase-level edge propagates to every task under it: QT1 and QT2 inherit Q's needs
    # PHub, so PHub unlocks both even though neither names PHub itself.
    A = log.append
    A("phase.added", "P", {"title": "p"})
    A("task.added", "PHub", {"parent": "P", "globs": ["hub/**"]})
    A("phase.added", "Q", {"title": "q", "needs": ["PHub"]})
    A("task.added", "QT1", {"parent": "Q", "globs": ["q1/**"]})
    A("task.added", "QT2", {"parent": "Q", "globs": ["q2/**"]})
    counts = _unlock_counts(fold(log.read_all()), Config.load())
    assert counts.get("PHub", 0) == 2


def test_unlock_counts_do_not_alias_the_dependents_list(log):
    # Insertion order Mid, Leaf, Hub: Mid is processed first. The buggy code aliased
    # dependents[Mid] and emptied it by the DFS, so Hub's later traversal saw an empty list
    # and under-counted Hub (1 instead of 2) depending on item order.
    A = log.append
    A("phase.added", "P", {"title": "p"})
    A("task.added", "Mid", {"parent": "P", "globs": ["m/**"], "needs": ["Hub"]})
    A("task.added", "Leaf", {"parent": "P", "globs": ["l/**"], "needs": ["Mid"]})
    A("task.added", "Hub", {"parent": "P", "globs": ["h/**"]})
    counts = _unlock_counts(fold(log.read_all()), Config.load())
    assert counts["Hub"] == 2  # Mid and Leaf
    assert counts["Mid"] == 1  # Leaf


def test_unlock_ranks_the_hub_ahead_of_a_leaf(log):
    _chain(log)
    # The shipped default (id) order puts the leaf first; selecting `unlock` promotes the hub.
    assert _ready(log, order=list(DEFAULT_ORDER)) == ["ALeaf", "ZHub"]
    assert _ready(log, order=["unlock", "id"]) == ["ZHub", "ALeaf"]


def test_an_explicit_order_without_unlock_keeps_the_id_tiebreak(log):
    _chain(log)
    # Passing the shipped default (no unlock) explicitly yields the same id-order result as
    # selecting unlock would flip: omitting unlock preserves the default ordering.
    assert _ready(log, order=list(DEFAULT_ORDER)) == ["ALeaf", "ZHub"]
