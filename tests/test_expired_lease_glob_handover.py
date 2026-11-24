"""`wait --lease` and `update --globs` name the unmerged commits of an expired lease's branch
before they hand its files over (B-expired-lease-glob-handover).

Expiry frees a lease's FILES (claim of another item takes them), because a crashed agent's
tree is recovered, not stolen. But `wait --lease <path>` said "free of other agents' leases:
claim what you need now" the moment UX-output-caps' lease ran out, and a plain `update
--globs` took two files its branch still held unmerged commits to, without a word. The
verdict stays READY and the update stays accepted; both now say what the expired branch holds.
"""

from __future__ import annotations

import subprocess
import time

from conftest import run_cli

from ddflow.api import items as AI
from ddflow.api import lifecycle as A
from ddflow.infra.log import EventLog

HOLDER, ME = "agent-holder", "agent-me"


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _expired_with_unmerged_commit(repo):
    """X1 held src/a.py under HOLDER, whose lease ran out; its branch is one commit ahead."""
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X1", "--title", "X1", "--globs", "src/a.py")
    run_cli(repo, "task", "add", "M1", "--title", "M1", "--globs", "src/m.py")
    _git(repo, "branch", "ddflow/X1")
    _git(repo, "checkout", "-q", "ddflow/X1")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "src/a.py")
    _git(repo, "commit", "-q", "-m", "work on a")
    _git(repo, "checkout", "-q", "main")
    EventLog(repo, HOLDER).append(
        "lease.acquired",
        "X1",
        {
            "holder": HOLDER,
            "at": time.time() - 100000,
            "ttl_s": 600,
            "globs": ["src/a.py"],
            "branch": "ddflow/X1",
            "worktree": "",
            "kind": "task",
            "mode": "declared",
            "note": "",
            "optimistic": [],
            "resources": [],
        },
    )
    EventLog(repo, HOLDER).append("item.started", "X1", {})
    assert A.claim(repo, "M1", no_worktree=True, agent=ME).ok


def test_wait_for_a_file_an_expired_lease_has_unmerged_work_on_says_so(repo):
    _expired_with_unmerged_commit(repo)
    out = A.wait(repo, lease="src/a.py", timeout_s=0, agent="agent-waiter")
    assert out.data["woke"], out  # the files ARE free: claim of another item takes them
    expired = out.data["expired_leases"]
    assert [(e["item"], e["holder"], e["unmerged"]) for e in expired] == [("X1", HOLDER, 1)], out
    assert "X1" in out.data["advice"] and "unmerged" in out.data["advice"], out.data["advice"]


def test_wait_for_a_file_no_expired_branch_touches_stays_plain(repo):
    _expired_with_unmerged_commit(repo)
    out = A.wait(repo, lease="src/free.py", timeout_s=0, agent="agent-waiter")
    assert out.data["woke"] and "expired_leases" not in out.data, out
    assert "unmerged" not in out.data["advice"]


def test_update_taking_a_file_an_expired_lease_has_unmerged_work_on_names_it(repo):
    _expired_with_unmerged_commit(repo)
    out = AI.update(repo, "M1", AI.ItemEdit(globs=["src/m.py", "src/a.py"]), agent=ME)
    assert out.ok, out.reason  # accepted, as before
    held = out.data["globs_expired"]
    assert [(e["item"], e["unmerged"], e["globs"]) for e in held] == [("X1", 1, ["src/a.py"])], out


def test_update_over_files_no_expired_lease_holds_adds_nothing(repo):
    _expired_with_unmerged_commit(repo)
    out = AI.update(repo, "M1", AI.ItemEdit(globs=["src/m.py", "src/other.py"]), agent=ME)
    assert out.ok and "globs_expired" not in out.data, out


def test_the_update_message_prints_the_expired_branch(repo):
    from ddflow.surfaces.update_message import update_message

    _expired_with_unmerged_commit(repo)
    out = AI.update(repo, "M1", AI.ItemEdit(globs=["src/m.py", "src/a.py"]), agent=ME)
    text = update_message("M1", out.data)
    assert "expired:" in text and "X1" in text and "1 unmerged commit(s)" in text, text
