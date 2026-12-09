"""Effect/fence regression tests split from the recovery safe-pass legacy module."""

from __future__ import annotations

import contextlib
import time
from dataclasses import replace

import pytest
from conftest import run_cli
from test_recovery_safe_pass import _action, _expired_plan, _stale_backlog_plan

from ddflow.api import reporting as REPORTING
from ddflow.api.lifecycle.complete import abandoning as abandon_ops
from ddflow.config import Config
from ddflow.core import recovery_plan as RP
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.infra.log import _lock as event_locks
from ddflow.services import leases as L
from ddflow.services import recovery as SR
from ddflow.services import recovery_measurement as RM
from ddflow.services.leases import lifecycle as lease_lifecycle
from ddflow.services.leases import recovery as scanner
from ddflow.services.treefence import tree_snapshot


def test_legacy_blocker_limit_patch_reaches_measurement(monkeypatch):
    """The split must retain monkeypatch compatibility without owning a second default."""
    seen = {}
    monkeypatch.setattr(L, "_SHOWN_BLOCKERS", 1)
    monkeypatch.setattr(RM, "_note_landed", lambda *args, **kwargs: seen.update(kwargs))

    scanner._note_landed()

    assert seen["shown_blockers"] == 1


def test_propose_and_operator_actions_have_no_effect(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    before = [e.id for e in log.read_all()]
    actions = [
        RP.Action("T1", RP.PROPOSE, "claim", "proposal"),
        RP.Action("T2", RP.OPERATOR, "decide", "decision"),
    ]

    rows = SR.apply(repo, log, "recovery-test", actions)

    assert [r["applied"] for r in rows] == [False, False]
    assert all("shown only" in r["note"] for r in rows)
    assert [e.id for e in log.read_all()] == before


def test_fingerprint_batches_large_file_sets_and_detects_content(repo, monkeypatch):
    """A large path set has a real bounded identity, not an unbounded argv or missing digest."""
    _log, wt, _planned = _stale_backlog_plan(repo)
    directory = wt / "many"
    directory.mkdir()
    for index in range(700):
        (directory / f"f-{index:04}.txt").write_text(f"content {index}\n")
    run_git = W.git
    calls = []

    def check_batches(root, *args, **kwargs):
        if args and args[0] == "hash-object":
            paths = args[2:]
            assert 0 < len(paths) <= 256
            assert sum(len(name) + 1 for name in paths) <= 60_000
            calls.append(paths)
        return run_git(root, *args, **kwargs)

    monkeypatch.setattr(W, "git", check_batches)
    first = tree_snapshot(repo, str(wt), "")[1]
    (directory / "f-0377.txt").write_text("changed after the snapshot\n")
    second = tree_snapshot(repo, str(wt), "")[1]

    assert first and second and first != second
    assert len(calls) >= 4


@pytest.mark.parametrize(
    ("effect", "holder"), [("expire", "old-owner"), ("abandon", "incoming-owner")]
)
def test_remote_cleanup_runs_once_after_the_outer_transaction(repo, monkeypatch, effect, holder):
    """The backend runs outside the lock, not both before and inside its caller's transaction."""
    if effect == "expire":
        log, action, _claimed = _expired_plan(repo, monkeypatch)
    else:
        log, wt, _planned = _stale_backlog_plan(repo)
        recorded = fold(log.read_all()).items["T1"]
        assert L._acquire_locked(
            log,
            Config.load(repo),
            "T1",
            worktree=str(wt),
            branch=recorded.branch,
            holder=holder,
            force=True,
        )
        later = time.time() + 4000.0
        monkeypatch.setattr(L.time, "time", lambda: later)
        planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
        action = _action(planned.data["found"], "abandon_stale_backlog")
    configuration = Config.load(repo)
    remote_config = replace(configuration, flow=replace(configuration.flow, claims="remote"))
    monkeypatch.setattr(Config, "load", lambda _repo: remote_config)
    calls = []

    def drop(log_, item, owner):
        assert not event_locks._HELD.get(event_locks._held_key(log_.lock_path), 0)
        calls.append((item, owner))

    monkeypatch.setattr(lease_lifecycle, "_remote_drop", drop)
    first = SR.apply(repo, log, "recovery-test", [action], remote_config)
    second = SR.apply(repo, log, "recovery-test", [action], remote_config)

    assert first[0]["applied"] is True, first
    assert second[0]["applied"] is False, second
    assert calls == [("T1", holder)]


@pytest.mark.parametrize(
    ("staged", "after_scan"), [(s, a) for s in (False, True) for a in (False, True)]
)
def test_tracked_deletion_fences_work_before_settlement(repo, staged, after_scan):
    """An unchanged deletion is serializable work; a newly observed deletion blocks."""
    log, wt, action = _stale_backlog_plan(repo)
    tracked = W.git_paths(wt, "ls-files")
    assert tracked
    deleted = wt / tracked[0]

    def delete():
        if staged:
            W.git(wt, "rm", "--", tracked[0], check=True)
        else:
            deleted.unlink()

    if not after_scan:
        delete()
        planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
        action = _action(planned.data["found"], "abandon_stale_backlog")

    if after_scan:
        delete()
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is not after_scan, rows
    assert fold(log.read_all()).items["T1"].terminal is not after_scan


def test_read_only_recovery_never_hashes_working_files(repo, monkeypatch):
    """Inspection is cheap/read-only; only a real plan captures the content fence."""
    log, wt, _planned = _stale_backlog_plan(repo)
    (wt / "new-work.txt").write_text("observable current content\n")
    run_git = W.git
    hashes = []

    def record_hashes(root, *args, **kwargs):
        if args and args[0] == "hash-object":
            hashes.append(args)
        return run_git(root, *args, **kwargs)

    monkeypatch.setattr(W, "git", record_hashes)
    before = [event.id for event in log.read_all()]
    REPORTING.recover(repo, agent="observer")
    assert hashes == []
    assert [event.id for event in log.read_all()] == before

    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert hashes
    assert any(
        row.get("evidence", {}).get("effect") == "abandon_stale_backlog"
        for row in planned.data["found"]
    )


@pytest.mark.parametrize("special", ["symlink", "gitlink"])
def test_fingerprint_handles_symlinks_and_gitlinks(repo, special):
    """Symlinks hash their literal targets and gitlinks never enter hash-object as directories."""
    _log, wt, _planned = _stale_backlog_plan(repo, special)
    first = tree_snapshot(repo, str(wt), "")[1]
    second = tree_snapshot(repo, str(wt), "")[1]

    assert first and second and first == second
    if special == "symlink":
        (wt / "dangling").unlink()
        (wt / "dangling").symlink_to("missing-target-three")
    else:
        (wt / "vendor" / "file.txt").write_text("different submodule content\n")
        W.git(wt / "vendor", "add", "file.txt", check=True)
        W.git(wt / "vendor", "commit", "-qm", "advance gitlink", check=True)
    advanced = tree_snapshot(repo, str(wt), "")[1]
    assert advanced and advanced != first


def test_dirty_submodule_content_is_explicitly_unmeasurable_and_not_abandoned(repo):
    """Nested edits at unchanged HEAD must not inherit a safe-looking outer fingerprint."""
    log, wt, _planned = _stale_backlog_plan(repo, "gitlink")
    (wt / "vendor" / "file.txt").write_text("first inner edit after the release\n")
    assert W.status(wt / "vendor"), "fixture must have a dirty nested repository"
    inner_head = W.head_sha(wt / "vendor")
    first = tree_snapshot(repo, str(wt), "")
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert not first[1]
    assert all(row["cls"] != RP.SAFE_AUTO for row in planned.data["found"] if row["item"] == "T1")

    (wt / "vendor" / "file.txt").write_text("another nested edit at unchanged HEAD\n")
    assert W.head_sha(wt / "vendor") == inner_head
    assert tree_snapshot(repo, str(wt), "")[1] == ""
    applied = REPORTING.recover(repo, all=True, apply=True, agent="recovery-test")

    assert applied.exit == 0, applied.reason
    assert not fold(log.read_all()).items["T1"].terminal
    assert all(
        rec.salvageable is None for rec in L.scan(log, Config.load(repo), repo) if rec.item == "T1"
    )


@pytest.mark.parametrize(("measured", "expected"), [(True, True), (False, True), (None, False)])
def test_stale_backlog_requires_a_measurement(measured, expected):
    """Unknown trees never enter SAFE_AUTO; both known clean and known dirty states remain valid."""
    row = {"code_behind": 0, "behind": 1, "unmerged_commits": 0, "salvageable": measured}
    assert RP._stale_backlog(row, RP.Limits()) is expected


def test_deferred_disposal_runs_once_outside_the_append_lock(repo, monkeypatch):
    """The existing disposer is invoked by its closure after settlement, not a new API import."""
    log, _wt, action = _stale_backlog_plan(repo)
    lock_depths = []

    def dispose(_repo, _config, log, _item, _cwd):
        lock_depths.append(event_locks._HELD.get(event_locks._held_key(log.lock_path), 0))
        return {"disposed": True}

    monkeypatch.setattr(abandon_ops, "_dispose", dispose)
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is True, rows
    assert lock_depths == [0]


@pytest.mark.parametrize("available", [True, False])
def test_recovery_result_rows_preserve_input_order_on_early_refusal(repo, monkeypatch, available):
    """Repair-last execution cannot reassign early-stop outcomes to the wrong effects."""
    log = EventLog(repo, "seed")
    actions = [
        RP.Action(
            "repair-item", RP.SAFE_AUTO, "repair", "repair", evidence={"effect": "repair_base_ref"}
        ),
        RP.Action(
            "abandon-item",
            RP.SAFE_AUTO,
            "abandon",
            "abandon",
            evidence={"effect": "abandon_stale_backlog"},
        ),
    ]

    @contextlib.contextmanager
    def held_lock(_repo):
        yield available

    effects = []
    monkeypatch.setattr(SR, "pass_lock", held_lock)
    monkeypatch.setattr(SR, "kill_switch", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        SR, "_one_safe", lambda *args: effects.append(args) or {"item": "wrong", "applied": True}
    )

    rows = SR.apply(repo, log, "recovery-test", actions)

    assert [row["item"] for row in rows] == ["repair-item", "abandon-item"]
    assert effects == []
    assert all(row["applied"] is False for row in rows)
