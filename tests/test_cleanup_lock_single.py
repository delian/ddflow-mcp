"""Single-item cleanup removes the finished tree without the events lock
(Block-single-cleanup-under-lock).

`cleanup --item X --apply` wrapped the whole `git worktree remove` in `log.transaction()`
(observed held for over 190 s), so every other writer timed out meanwhile.
"""

from __future__ import annotations

from test_cleanup_lock_scope import _while_parked
from test_finished_tree_sweep import _finish, _seed

from ddflow import api
from ddflow.config import Config
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import cleanup as CL
from ddflow.services import leases as L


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


def test_single_item_cleanup_keeps_a_tree_leased_after_it_was_judged(repo, monkeypatch):
    """The judgement is made without the lock, so a lease that lands before the removal must
    still save the tree: the disposal re-reads under the lock it reserves the tree with."""
    monkeypatch.chdir(repo)
    tree = _seed(repo, "T1")
    _finish(repo, "T1")
    real = CL.dispose_finished

    def leased_first(*args, **kwargs):
        L.acquire(EventLog(repo, "worker"), Config.load(repo), "T1", worktree=str(tree), force=True)
        return real(*args, **kwargs)

    monkeypatch.setattr(CL, "dispose_finished", leased_first)
    out = api.cleanup(repo, apply=True, item="T1", agent="sweeper")

    assert tree.exists()
    assert "no longer finished and released" in str(out), out
