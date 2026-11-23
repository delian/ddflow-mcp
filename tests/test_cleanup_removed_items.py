"""B37d52cecc7: cleanup must not call a REMOVED item open or running.

`survey` copied `item.state` for the tree and the branch of an item that `task.removed` had taken
out of the queue, so a leftover read "item T1 is running" for work `ddflow show` says is removed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import cleanup as CL


def _claimed_then_removed(repo: Path) -> Path:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T1", {"parent": "P1", "title": "T1", "globs": ["f.txt"]})
    out = LC.claim(repo, "T1", agent="worker")
    assert out.exit == 0, out.reason
    tree = Path(out.data["worktree"])
    (tree / "f.txt").write_text("work\n")
    LC.release(repo, "T1", agent="worker")
    log.append("task.removed", "T1", {"reason": "not wanted"})
    return tree


def _plan(repo: Path):
    return CL.survey(repo, Config.load(repo), fold(EventLog(repo).read_all(), strict=False))


def test_a_removed_items_tree_is_not_called_open_or_running(repo):
    tree = _claimed_then_removed(repo)
    t = next(x for x in _plan(repo).trees if x.path == str(tree))
    assert t.item == "T1" and t.item_state == "removed", t.item_state
    assert "is removed" in t.render() and "is running" not in t.render()
    assert "is open" not in t.render()


def test_a_removed_items_stale_branch_is_not_called_open_or_running(repo):
    tree = _claimed_then_removed(repo)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], check=True
    )  # the tree goes, the branch stays
    stale = [x for x in _plan(repo).stale_branches if x.item == "T1"]
    assert stale and stale[0].item_state == "removed", [x.item_state for x in stale]
