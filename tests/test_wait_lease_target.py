"""`wait --lease <holder|item|file>` waits for a LEASE, not for "anything ready".

A bare `wait` returns the first ready item at once -- right for an idle agent, useless for one
whose files are held. `--lease` names what to wait on: an agent id (until it holds nothing),
an item id (until its holder releases), or a path/glob (until no live lease covers it).
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from conftest import run_cli
from test_expired_lease_glob_handover import _expired_with_unmerged_commit

from ddflow.api import lifecycle as A

HOLDER, WAITER = "agent-holder", "agent-waiter"


@pytest.fixture
def proj(repo: Path) -> Path:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/a.py")
    run_cli(
        repo, "task", "add", "T9", "--title", "T9 fixture", "--globs", "src/unrelated.py"
    )  # ready, and unrelated
    assert A.claim(repo, "T1", no_worktree=True, agent=HOLDER).ok
    return repo


def test_a_bare_wait_returns_an_unrelated_ready_item(proj):
    out = A.wait(proj, timeout_s=0, agent=WAITER)
    assert out.data["ready"] == ["T9"], out.data  # the reported behaviour, documented


def test_wait_on_a_held_file_blocks_while_its_holder_holds_it(proj):
    out = A.wait(proj, lease="src/a.py", timeout_s=0, agent=WAITER)
    assert not out.data["woke"] and out.data["waiting_on"] == ["T1"], out.data
    assert "agent-holder" in out.reason, out.reason


def test_wait_on_a_holder_blocks_while_it_holds_anything(proj):
    out = A.wait(proj, lease=HOLDER, timeout_s=0, agent=WAITER)
    assert not out.data["woke"] and out.data["waiting_on"] == ["T1"], out.data


def test_wait_on_an_item_id_blocks_while_the_item_is_held(proj):
    out = A.wait(proj, lease="T1", timeout_s=0, agent=WAITER)
    assert not out.data["woke"], out.data
    assert out.data["waiting_on"] == ["T1"], out.data
    assert "agent-holder" in out.reason, out.reason


def test_an_item_id_does_not_shadow_a_holder_with_the_same_name(proj):
    assert A.release(proj, "T1", agent=HOLDER).ok
    assert A.claim(proj, "T9", no_worktree=True, agent="T1").ok
    out = A.wait(proj, lease="T1", timeout_s=0, agent=WAITER)
    assert not out.data["woke"], out.data
    assert out.data["waiting_on"] == ["T9"], out.data


def test_an_item_id_does_not_shadow_a_literal_glob_with_the_same_name(proj):
    assert A.release(proj, "T1", agent=HOLDER).ok
    run_cli(proj, "update", "T9", "--globs", "T1")
    assert A.claim(proj, "T9", no_worktree=True, agent=HOLDER).ok
    out = A.wait(proj, lease="T1", timeout_s=0, agent=WAITER)
    assert not out.data["woke"], out.data
    assert out.data["waiting_on"] == ["T9"], out.data


def test_an_item_with_expired_unmerged_work_keeps_the_handover_warning(repo):
    _expired_with_unmerged_commit(repo)
    out = A.wait(repo, lease="X1", timeout_s=0, agent=WAITER)
    assert out.data["woke"], out.data
    expired = out.data["expired_leases"]
    assert [(e["item"], e["holder"], e["unmerged"]) for e in expired] == [("X1", HOLDER, 1)], (
        out.data
    )
    assert "X1" in out.data["advice"] and "unmerged" in out.data["advice"], out.data


def test_wait_on_a_free_file_is_ready_at_once(proj):
    out = A.wait(proj, lease="src/free.py", timeout_s=0, agent=WAITER)
    assert out.data["woke"] and out.data["ready"] == ["src/free.py"], out.data


def test_wait_on_a_file_wakes_when_the_holder_releases(proj):
    assert not A.wait(proj, lease="src/*.py", timeout_s=0, agent=WAITER).data["woke"]  # held now

    def release():
        time.sleep(1.0)
        A.release(proj, "T1", agent=HOLDER)

    t = threading.Thread(target=release, daemon=True)
    t.start()
    out = A.wait(proj, lease="src/*.py", timeout_s=20, poll_s=0.2, agent=WAITER)
    t.join(5)
    assert out.data["woke"], out.data


def test_lease_and_item_together_are_refused(proj):
    out = A.wait(proj, item="T1", lease="src/a.py", timeout_s=0, agent=WAITER)
    assert out.exit == 1 and "lease" in out.reason, (out.exit, out.reason)


def test_a_shared_glob_is_not_held_against_a_waiter(proj):
    assert run_cli(proj, "config", "lease.shared_globs", '["docs/CHANGELOG.md"]')[0] == 0
    run_cli(proj, "task", "add", "T5", "--title", "T5 fixture", "--globs", "docs/CHANGELOG.md")
    assert A.claim(proj, "T5", no_worktree=True, agent=HOLDER).ok
    out = A.wait(proj, lease="docs/CHANGELOG.md", timeout_s=0, agent=WAITER)
    assert out.data["woke"], out.data  # claim would grant it too


def test_waiting_on_your_own_leases_is_refused_not_ready(proj):
    out = A.wait(proj, lease=HOLDER, timeout_s=0, agent=HOLDER)
    assert not out.data["woke"] and not out.data["waitable"], out.data
    assert "never ends" in out.reason, out.reason


def test_waiting_on_your_own_item_is_refused_not_ready(proj):
    out = A.wait(proj, lease="T1", timeout_s=0, agent=HOLDER)
    assert not out.data["woke"] and not out.data["waitable"], out.data
    assert "never ends" in out.reason, out.reason


def test_own_item_does_not_mask_a_same_named_other_holder(proj):
    assert A.claim(proj, "T9", no_worktree=True, agent="T1").ok
    out = A.wait(proj, lease="T1", timeout_s=0, agent=HOLDER)
    assert not out.data["woke"] and out.data["waitable"], out.data
    assert out.data["waiting_on"] == ["T9"], out.data
