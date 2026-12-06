"""`_adopt` judges tree conflicts against the log under the tree's reservation (B1eb29ea912).

The interleaving is deterministic: T2's state is folded, then T1 adopts the shared tree, then
T2 binds with its older state. T2 must be refused, naming T1.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git_quiet as _git

from ddflow import api
from ddflow.api._base import _load
from ddflow.api.lifecycle import _claim_helpers as CH
from ddflow.core.model import fold
from ddflow.services.leaseclock import localize


def test_a_stale_snapshot_does_not_let_two_items_adopt_one_tree(repo):
    run_cli(repo, "init")
    tree = repo.parent / "shared-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "shared-work")
    for iid in ("T1", "T2"):
        run_cli(repo, "task", "add", iid, "--title", iid, "--globs", f"{iid}.py")
    log, cfg, _ = _load(repo, "agent-two")
    stale = localize(fold(log.read_all(), strict=False), log, time.time())  # before T1 adopts
    assert api.claim(repo, "T1", called_from=tree).exit == 0  # the peer wins the race

    out = CH._bind_tree(
        repo, log, cfg, stale, "T2", None, False, called_from=tree, no_worktree=False
    )

    assert getattr(out, "exit", None) == 3, f"T2 adopted a tree T1 already holds: {out}"
    assert out.data.get("conflicts_with") == "T1", out
