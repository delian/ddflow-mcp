"""B900f0b671b: a process standing in an item's worktree under ANOTHER identity -- a reviewer
agent (roborev/kilo) that obeys the repo's "before ending: ddflow stop", a hook, a stray
shell -- must not pause or release the LIVE claim of the agent that holds the item.

Root cause: `stop` and `pause` counted "I stand in the item's leased tree" as holding it,
whoever asked. That exception exists for the lapsed claim left RUNNING after its holder
vanished (R63d0066ef7), so it now applies only to a lease that is no longer live.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

HOLDER, REVIEWER = "lane-a", "Monster3-T1-tree-default"
NOTE = "review agent leaving"


def _item(repo, item="T1"):
    return fold(EventLog(repo).read_all(), strict=False).items[item]


def _claimed(repo, item="T1") -> Path:
    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    assert run_cli(repo, "task", "add", item, "--title", item, "--globs", "a.py")[0] == 0
    code, out, err = run_cli(repo, "--agent", HOLDER, "--json", "claim", item)
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def test_stop_in_the_tree_under_another_identity_leaves_a_live_claim_alone(repo):
    """The incident: the reviewer's `ddflow stop` paused the item and released the lease."""
    tree = _claimed(repo)
    out = P.stop(repo, agent=REVIEWER, called_from=tree)
    assert not out.data.get("paused"), out.data
    it = _item(repo)
    assert it.lease is not None and it.lease.holder == HOLDER, "the holder's claim was released"
    assert not it.paused


def test_pause_in_the_tree_under_another_identity_is_refused_while_the_claim_is_live(repo):
    tree = _claimed(repo)
    out = A.pause(repo, "T1", note=NOTE, agent=REVIEWER, called_from=tree)
    assert out.exit == 3 and HOLDER in out.reason
    assert _item(repo).lease.holder == HOLDER


def test_a_lapsed_claim_is_still_handed_back_from_its_tree(repo, monkeypatch):
    """What the tree exception is for (R63d0066ef7): the holder is gone, its lease lapsed,
    and whoever stands in the tree may pause it rather than leave it RUNNING."""
    tree = _claimed(repo)
    lease = _item(repo).lease
    grace = Config.load(repo).lease.grace_s
    late = lease.renewed_at + lease.ttl_s + grace + 60
    monkeypatch.setattr(P, "_now", lambda: late)
    out = P.stop(repo, agent=REVIEWER, called_from=tree)
    assert out.data.get("paused") == ["T1"], out.data
    assert _item(repo).lease is None


def test_the_holder_still_stops_its_own_item(repo):
    tree = _claimed(repo)
    out = P.stop(repo, agent=HOLDER, called_from=tree, auto=True)
    assert out.data.get("paused") == ["T1"], out.data


def test_the_cli_stop_from_inside_the_tree_with_no_agent_leaves_a_live_claim_alone(repo):
    """The incident's exact invocation: `ddflow stop` run in the item's worktree with no
    --agent (a reviewer obeying the repo instructions), so its identity is derived from the
    tree, while the live lease is a lane's."""
    import os
    import sys

    tree = _claimed(repo)
    env = {k: v for k, v in os.environ.items() if k not in ("DDFLOW_AGENT",)}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    done = subprocess.run(
        [sys.executable, "-m", "ddflow", "stop"], cwd=tree, env=env,
        capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    # It ran, as itself, and found nothing of its own: exit 2 ("holds nothing"), never a crash
    # that would leave the claim alone for the wrong reason.
    assert done.returncode == 2 and "holds nothing" in done.stdout + done.stderr, (
        done.returncode,
        done.stdout + done.stderr,
    )
    it = _item(repo)
    assert it.lease is not None and it.lease.holder == HOLDER, done.stdout + done.stderr
    assert not it.paused
