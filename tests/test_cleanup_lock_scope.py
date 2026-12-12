"""Deleting a tree never happens under the event log's global append lock
(Block-rmtree-under-events-lock).

`cleanup --apply` deleted a ci scratch tree (a `.venv`: tens of thousands of files) and ran
`git worktree prune` inside `log.transaction()`, so every other writer timed out meanwhile
(observed held for 351 s). The first test parks the slow step and asks an unrelated writer to
append.
"""

from __future__ import annotations

import threading
from pathlib import Path

from conftest import run_cli
from test_ci_scratch_leftovers import _commit, _dead_owner, _leaf_scratch, _owner_marker
from test_finished_tree_sweep import _finish, _seed

from ddflow import api
from ddflow.infra import fsio
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog


def _while_parked(monkeypatch, module, name, run, *, only=None) -> list:
    """Run ``run`` in a thread, park it inside ``module.name`` and append meanwhile.
    ``only`` picks the calls that park."""
    parked, release = threading.Event(), threading.Event()
    real = getattr(module, name)

    def slow(*args, **kwargs):
        if only is not None and not only(*args):
            return real(*args, **kwargs)
        parked.set()
        assert release.wait(timeout=60), "the test never released the removal"
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, slow)
    result: list = []
    errors: list = []

    def target() -> None:
        try:
            result.append(run())
        except BaseException as exc:  # reported by the assertion below, not by the thread
            errors.append(exc)

    thread = threading.Thread(target=target)
    thread.start()
    try:
        assert parked.wait(timeout=60), f"{name} was never reached: {result} {errors}"
        repo = Path.cwd()
        EventLog(repo, "other", lock_timeout_s=3.0).append(
            "session.note", "unrelated", {"text": "append while a removal is stalled"}
        )
    finally:
        release.set()
        thread.join(timeout=120)
    assert not errors, errors
    return result


def _scratch(repo: Path) -> Path:
    run_cli(repo, "init")
    _commit(repo, {"f.txt": "f\n"}, "base")
    tree = _leaf_scratch(repo)
    _dead_owner(_owner_marker(tree))
    return tree


def test_pruning_a_scratch_tree_does_not_hold_the_log_lock(repo, monkeypatch):
    monkeypatch.chdir(repo)
    tree = _scratch(repo)

    out = _while_parked(
        monkeypatch,
        fsio,
        "rmtree_owned",
        lambda: api.cleanup(repo, apply=True, agent="sweeper"),
    )

    assert not tree.exists(), out[0].data["performed"]
    assert any("pruned leftover ci scratch tree" in line for line in out[0].data["performed"])


def test_git_worktree_prune_of_a_scratch_tree_does_not_hold_the_log_lock(repo, monkeypatch):
    monkeypatch.chdir(repo)
    tree = _scratch(repo)

    _while_parked(
        monkeypatch,
        W,
        "git",
        lambda: api.cleanup(repo, apply=True, agent="sweeper"),
        only=lambda _root, *args: args == ("worktree", "prune"),
    )

    assert not tree.exists()


def test_a_scratch_tree_already_being_pruned_is_left_to_that_sweep(repo, monkeypatch):
    """With the lock let go, the tree's own reservation keeps a second sweep off it."""
    monkeypatch.chdir(repo)
    tree = _scratch(repo)

    with W.reserve(repo, tree, 0):
        out = api.cleanup(repo, apply=True, agent="sweeper")

    assert tree.exists(), out.data["performed"]
    assert any("already being removed" in line for line in out.data["performed"])


def test_a_finished_item_leased_again_before_the_removal_keeps_its_tree(repo, monkeypatch):
    """The finished/released check is re-read under the lock the reservation is taken under,
    not only in the caller's earlier read."""
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.services import cleanup as CL
    from ddflow.services import leases as L

    tree = _seed(repo, "T2")
    _finish(repo, "T2")
    log, cfg = EventLog(repo, "sweeper"), Config.load(repo)
    stale = fold(log.read_all(), strict=False).items["T2"]
    L.acquire(EventLog(repo, "worker"), cfg, "T2", worktree=str(tree), force=True)

    disposed = CL.dispose_finished(repo, cfg, log, stale)

    assert tree.exists(), disposed
    assert disposed.removed == "", disposed
