"""B352f5d8f05: a merge whose events lock is busy right after git landed still records its outcome.

Two guards. The records after the landing retry a contended events lock (bounded by
`[lease].record_lock_wait_s`), and a re-run of a merge that died anyway recognises its branch
already on the base with no merge gate and records it instead of refusing "nothing ahead".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from test_na_required_gate import _worktree_with_change

from ddflow.api.lifecycle.merge import merge as do_merge
from ddflow.core.model import fold
from ddflow.infra import fsio as fsio_mod
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import AppendLockTimeout


def _setup(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "note", "--globs", "docs/**")
    _worktree_with_change(repo, "docs/note.md")
    pass_pipeline(repo, "T1", omit=("merge",))


def _busy_after_landing(monkeypatch, *, times: int) -> dict:
    """The events lock times out `times` acquires once git's merge has landed."""
    seen = {"landed": False, "left": times, "hit": 0}
    real_lock, real_merge = fsio_mod.file_lock, W.merge

    def merge(*a, **kw):
        r = real_merge(*a, **kw)
        seen["landed"] = r.ok
        return r

    def lock(path, timeout_s=None, **kw):
        if seen["landed"] and timeout_s and Path(path).name == "events.lock" and seen["left"] != 0:
            seen["left"] -= 1
            seen["hit"] += 1
            raise fsio_mod.LockTimeout(Path(path), timeout_s)
        return real_lock(path, timeout_s, **kw)

    monkeypatch.setattr(W, "merge", merge)
    monkeypatch.setattr(fsio_mod, "file_lock", lock)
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


def test_an_empty_branch_is_not_taken_for_a_landed_one(repo):
    """The recovery needs a branch that moved off its fork point: an item that never committed,
    while main advanced, still refuses with 'nothing ahead' and records no merge outcome."""
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "note", "--globs", "docs/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    (repo / "other.txt").write_text("main moves\n")
    import subprocess

    subprocess.run(["git", "-C", str(repo), "add", "other.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "main moves"], check=True)
    pass_pipeline(repo, "T1", omit=("merge",))
    out = do_merge(repo, "T1", agent="a1")
    assert out.exit != 0, out
    assert "no commits ahead" in out.reason, out.reason
    assert _merge_gate(repo) is None


def test_the_patient_log_forwards_every_append_argument_and_stops_at_its_budget():
    """Retries keep `observed` and a falsy payload as given, and a spent budget raises."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle.merge_landing import patient

    calls: list = []

    class Log:
        def append(self, kind, subject, data=None, *, observed=(), lock_timeout_s=None):
            calls.append((kind, subject, data, observed, lock_timeout_s))
            if len(calls) < 2:
                raise AppendLockTimeout("busy")
            return "ev"

    cfg = SimpleNamespace(lease=SimpleNamespace(record_lock_wait_s=30))
    assert patient(Log(), cfg).append("k", "s", None, observed=("e",)) == "ev"
    assert [c[2:4] for c in calls] == [(None, ("e",))] * 2

    class Busy:
        def append(self, *a, **kw):
            raise AppendLockTimeout("busy")

    spent = SimpleNamespace(lease=SimpleNamespace(record_lock_wait_s=0))
    with pytest.raises(AppendLockTimeout):
        patient(Busy(), spent).append("k", "s", {})
