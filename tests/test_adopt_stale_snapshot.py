"""`_adopt` judges tree conflicts against the log as it is under the tree's reservation (B1eb29ea912).

Two claims adopting the same caller tree serialize on the tree's reservation. The state
`_claim_once` folded before the lease acquisition is older than whatever the first claim
recorded meanwhile, so the second judged the conflict against a log that did not yet bind the
tree and both claims succeeded. The interleaving is made deterministic here: the second
claim's state is folded, then the first claim completes, then the second binds.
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
from ddflow.core import outcome as O
from ddflow.core.model import fold
from ddflow.services.leaseclock import localize


def test_a_stale_snapshot_does_not_let_two_items_adopt_one_tree(repo):
    run_cli(repo, "init")
    tree = repo.parent / "shared-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "shared-work")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")

    log, cfg, _ = _load(repo, "agent-two")
    stale = localize(fold(log.read_all(), strict=False), log, time.time())  # before T1 adopts

    first = api.claim(repo, "T1", called_from=tree)  # the peer wins the race
    assert first.exit == 0, first

    out = CH._bind_tree(repo, log, cfg, stale, "T2", None, False, tree, False)

    assert isinstance(out, O.Outcome), "T2 adopted a tree T1 already holds"
    assert out.exit == 3 and out.data.get("conflicts_with") == "T1", out
