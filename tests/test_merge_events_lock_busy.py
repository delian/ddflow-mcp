"""B352f5d8f05: a merge whose events lock is busy right after git landed still records its outcome.

Two guards. The records after the landing retry a contended events lock (bounded by
`[lease].record_lock_wait_s`), and a re-run of a merge that died anyway recognises its branch
already on the base with no merge gate and records it instead of refusing "nothing ahead".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from test_na_required_gate import _worktree_with_change

from ddflow.api.lifecycle.merge import merge as do_merge
from ddflow.core.model import fold
from ddflow.infra import fsio as fsio_mod
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.infra.log import _lock as LK
from ddflow.infra.log._lock import AppendLockTimeout


def git(where, *args):
    subprocess.run(["git", "-C", str(where), *args], check=True)


def _setup(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "note", "--globs", "docs/**")
    _worktree_with_change(repo, "docs/note.md")
    tree = fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree
    # Recorded from the item's own tree, as an agent working there does: the gates then name
    # the branch tip, the footprint the recovery looks for.
    pass_pipeline(W.load_path(repo, tree), "T1", omit=("merge",))


def _busy_after_landing(monkeypatch, *, times: int) -> dict:
    """The events lock times out `times` acquires once git's merge has landed."""
    seen = {"landed": False, "left": times, "hit": 0}
    real_lock, real_merge = LK.fair_lock, W.merge

    def merge(*a, **kw):
        r = real_merge(*a, **kw)
        seen["landed"] = r.ok
        return r

    def lock(path, timeout_s=None, **kw):  # the append lock's wait (`_lock.fair_lock`)
        if seen["landed"] and timeout_s and Path(path).name == "events.lock" and seen["left"] != 0:
            seen["left"] -= 1
            seen["hit"] += 1
            raise fsio_mod.LockTimeout(Path(path), timeout_s)
        return real_lock(path, timeout_s, **kw)

    monkeypatch.setattr(W, "merge", merge)
    monkeypatch.setattr(LK, "fair_lock", lock)
    return seen


def _merge_gate(repo):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates.get("merge")


def test_a_busy_events_lock_after_the_landing_is_retried(repo, monkeypatch):
    _setup(repo)
    seen = _busy_after_landing(monkeypatch, times=2)
    out = do_merge(repo, "T1", agent="a1")
    assert seen["hit"] == 2, "the lock was never contended after the landing"
    assert out.exit == 0, out
    assert _merge_gate(repo).outcome == "passed"


def test_a_rerun_records_a_merge_that_landed_without_its_outcome(repo, monkeypatch):
    _setup(repo)
    run_cli(repo, "config", "--set", "lease.record_lock_wait_s", "0")
    seen = _busy_after_landing(monkeypatch, times=-1)  # busy for good: the first run dies
    with pytest.raises(AppendLockTimeout):  # the half-written merge is the setup
        do_merge(repo, "T1", agent="a1")
    assert seen["hit"], "the lock was never contended after the landing"
    assert _merge_gate(repo) is None or _merge_gate(repo).outcome != "passed"

    seen["left"] = 0  # the other lane let go
    out = do_merge(repo, "T1", agent="a1")
    assert out.exit == 0, out
    assert _merge_gate(repo).outcome == "passed"
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].merged_sha


def test_a_rerun_refuses_a_dirty_tree_even_when_the_branch_already_landed(repo, monkeypatch):
    _setup(repo)
    run_cli(repo, "config", "--set", "lease.record_lock_wait_s", "0")
    seen = _busy_after_landing(monkeypatch, times=-1)
    with pytest.raises(AppendLockTimeout):  # the half-written merge is the setup
        do_merge(repo, "T1", agent="a1")
    assert seen["hit"]
    seen["left"] = 0
    tree = next(Path(repo, ".ddflow", "worktrees").glob("T1"), None) or next(
        Path(repo).glob("**/T1"), None
    )
    assert tree is not None
    (tree / "docs" / "note.md").write_text("uncommitted\n")
    out = do_merge(repo, "T1", agent="a1")
    assert out.exit != 0, out
    assert (tree / "docs" / "note.md").read_text() == "uncommitted\n"
    assert _merge_gate(repo) is None or _merge_gate(repo).outcome != "passed"


def test_a_branch_recycled_onto_the_target_is_not_taken_for_a_landed_one(repo):
    """The recovery needs this item's own footprint: a gate it recorded on the branch tip. A
    branch reset onto a commit the target already holds (the work lost, the target advanced)
    is an ancestor of the target too, but refuses 'no commits ahead' and records nothing."""
    _setup(repo)
    from ddflow.infra import worktree as W

    tree = W.load_path(repo, fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree)
    (repo / "other.txt").write_text("main moves\n")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-qm", "main moves")
    git(tree, "reset", "-q", "--hard", "main")  # the item's commit is gone; the tip is main's
    out = do_merge(repo, "T1", agent="a1")
    assert out.exit != 0, out
    assert "no commits ahead" in out.reason, out.reason
    assert _merge_gate(repo) is None


def test_the_patient_log_forwards_every_append_argument_and_stops_at_its_budget():
    """Retries keep `observed` and a falsy payload as given, and a spent budget raises."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle.merge_landing import _patient

    calls: list = []

    class Log:
        def append(self, kind, subject, data=None, *, observed=(), lock_timeout_s=None):
            calls.append((kind, subject, data, observed, lock_timeout_s))
            if len(calls) < 2:
                raise AppendLockTimeout("busy")
            return "ev"

    cfg = SimpleNamespace(lease=SimpleNamespace(record_lock_wait_s=30))
    assert _patient(Log(), cfg).append("k", "s", None, observed=("e",)) == "ev"
    assert [c[:2] + c[2:4] for c in calls] == [("k", "s", None, ("e",))] * 2
    _patient(Log(), cfg).append("k", "s", {}, lock_timeout_s=5.0)  # the caller's bound passes as is
    assert calls[-1][4] == 5.0 and len(calls) == 3

    class Busy:
        def append(self, *a, **kw):
            raise AppendLockTimeout("busy")

    spent = SimpleNamespace(lease=SimpleNamespace(record_lock_wait_s=0))
    with pytest.raises(AppendLockTimeout):
        _patient(Busy(), spent).append("k", "s", {})


def test_the_gate_footprint_needs_a_commit_only_when_gates_named_one(repo):
    from types import SimpleNamespace as NS

    from ddflow.api.lifecycle.merge_landing import _gated_at

    def rev():
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    base = rev()
    git(repo, "commit", "-q", "--allow-empty", "-m", "item work")
    work = rev()
    git(repo, "commit", "-q", "--allow-empty", "-m", "later")
    later = rev()

    def item(*named):
        gates = {
            f"g{n}": NS(evidence={"tree_sha": f"{sha[:12]}+clean"}) for n, sha in enumerate(named)
        }
        return NS(base_sha=base, gates=gates)

    assert _gated_at(repo, item(), later), "no gates, nothing to contradict"
    assert _gated_at(repo, NS(base_sha=base, gates={"g": NS(evidence={})}), later), "none named"
    assert _gated_at(repo, item(work), later), "a gate named the item's commit, in the history"
    assert _gated_at(repo, item(later), later), "a gate named this tip"
    assert not _gated_at(repo, item(base), later), "a gate run before the first commit says nothing"
    other = subprocess.run(  # a commit with no relation to the history: the branch was recycled
        [
            "git",
            "-C",
            str(repo),
            "commit-tree",
            "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
            "-m",
            "x",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert not _gated_at(repo, item(other), later), "gates named a commit not in the history"
    assert not _gated_at(repo, item(work, other), later), "one gate names a commit the branch lacks"
    assert _gated_at(repo, item(base, work), later), "a pre-commit gate beside an own one is fine"
    assert not _gated_at(repo, item("d" * 40, work), later), "an unplaceable gate commit refuses"
    assert _gated_at(repo, item(other, later), later), "a gate saw this very tip: the footprint"
    assert not _gated_at(repo, item("c" * 40), later), "a commit git cannot resolve is no footprint"
