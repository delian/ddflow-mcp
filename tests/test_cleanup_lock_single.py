"""Single-item cleanup removes the finished tree without the events lock
(Block-single-cleanup-under-lock).

`cleanup --item X --apply` wrapped the whole `git worktree remove` in `log.transaction()`
(observed held for over 190 s), so every other writer timed out meanwhile.
"""

from __future__ import annotations

from test_cleanup_lock_scope import _while_parked
from test_finished_tree_sweep import _finish, _seed

from ddflow import api
from ddflow.infra import worktree as W


def test_single_item_cleanup_does_not_hold_the_log_lock_while_removing(repo, monkeypatch):
    monkeypatch.chdir(repo)
    tree = _seed(repo, "T1")
    _finish(repo, "T1")

    out = _while_parked(
        monkeypatch,
        W,
        "remove",
        lambda: api.cleanup(repo, apply=True, item="T1", agent="sweeper"),
    )

    assert out[0].exit == 0, out[0].reason
    assert not tree.exists()
