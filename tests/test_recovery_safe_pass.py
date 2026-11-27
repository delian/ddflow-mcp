"""Regression coverage for DX-recovery-safe-pass's stale-measurement fences.

Every repository used here is pytest's disposable fixture. No recovery pass touches the
live checkout, pauses a real worker, or deletes an adopted worktree.
"""

from __future__ import annotations

import contextlib
import re
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.api import reporting as REPORTING
from ddflow.api.lifecycle.complete import abandoning as abandon_ops
from ddflow.config import Config
from ddflow.core import recovery_plan as RP
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.infra.log import _lock as event_locks
from ddflow.services import leases as L
from ddflow.services import mergequeue as MQ
from ddflow.services import recovery as SR
from ddflow.services.leases import lifecycle as lease_lifecycle
from ddflow.services.leases import recovery as lease_scan
from ddflow.services.treefence import tree_snapshot


def _action(rows: list[dict], effect: str) -> RP.Action:
    row = next(r for r in rows if r.get("evidence", {}).get("effect") == effect)
    return RP.Action(**row)


def _lease(action: RP.Action) -> None:
    assert action.evidence["effect"] == "expire"


def _expired_plan(repo: Path, monkeypatch: pytest.MonkeyPatch, agent: str = "old-owner"):
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    text = re.sub(r"(?m)^(ttl_s|grace_s) = .*\n", "", cfg.read_text())
    cfg.write_text(text.replace("[lease]\n", "[lease]\nttl_s = 10\ngrace_s = 0\n", 1))
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    claimed = LC.claim(repo, "T1", agent=agent)
    assert claimed.exit == 0, claimed.reason
    later = time.time() + 100.0
    monkeypatch.setattr(L.time, "time", lambda: later)
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert planned.exit == 0, planned.reason
    action = _action(planned.data["found"], "expire")
    _lease(action)
    return log, action, claimed


@pytest.mark.parametrize("change", ["renewed", "another-owner"])
def test_stale_expiry_never_expires_the_current_claim(repo, monkeypatch, change):
    """The scan's expiry candidate must not survive renewal or a different claimant."""
    log, action, claimed = _expired_plan(repo, monkeypatch)
    if change == "renewed":
        assert L.renew(log, "T1", holder="old-owner")
        holder = "old-owner"
    else:
        # Exercise the lease service directly in the sandbox, without opening an operator
        # approval request merely to construct the competing current owner fixture.
        from ddflow.config import Config

        item = fold(log.read_all()).items["T1"]
        current = item.lease
        acquired = L._acquire_locked(
            log,
            Config.load(repo),
            "T1",
            holder="new-owner",
            worktree=current.worktree,
            branch=current.branch,
            force=True,
        )
        assert acquired.holder == "new-owner"
        holder = "new-owner"

    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert "changed" in rows[0]["note"] or "live" in rows[0]["note"]
    current = fold(log.read_all()).items["T1"].lease
    assert current is not None
    assert current.holder == holder
    assert not current.expired_at
    assert Path(claimed.data["worktree"]).exists()


@pytest.mark.parametrize("change", ["renewed", "another-owner"])
def test_plain_sweep_never_expires_the_current_claim(repo, monkeypatch, change):
    """The no-all/no-plan sweep shares the exact-claim final expiry fence."""
    log, _planned, old_claim = _expired_plan(repo, monkeypatch)
    old_expire = lease_scan.expire
    changed = False

    def change_scan_then_expire(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            if change == "renewed":
                assert L.renew(log, "T1", holder="old-owner")
            else:
                from ddflow.config import Config

                item = fold(log.read_all()).items["T1"]
                current = item.lease
                acquired = L._acquire_locked(
                    log,
                    Config.load(repo),
                    "T1",
                    holder="new-owner",
                    worktree=current.worktree,
                    branch=current.branch,
                    force=True,
                )
                assert acquired.holder == "new-owner"
        return old_expire(*args, **kwargs)

    monkeypatch.setattr(lease_scan, "expire", change_scan_then_expire)
    result = REPORTING.recover(repo, apply=True, agent="recovery-test")

    holder = "old-owner" if change == "renewed" else "new-owner"
    assert result.exit == 0, result.reason
    current = fold(log.read_all()).items["T1"].lease
    assert current.holder == holder
    assert not current.expired_at
    assert Path(old_claim.data["worktree"]).exists()


def test_repeated_apply_records_one_expiry_and_one_attempt(repo, monkeypatch):
    """Two independent passes over unchanged state cannot double-count the recovery."""
    log, action, _claimed = _expired_plan(repo, monkeypatch)

    first = SR.apply(repo, log, "recovery-test", [action])
    second = SR.apply(repo, log, "recovery-test", [action])

    assert first[0]["applied"] is True, first
    assert second[0]["applied"] is False, second
    expiries = [e for e in log.read_all() if e.kind == "lease.expired" and e.subject == "T1"]
    assert len(expiries) == 1
    assert SR.attempt_counts(log)["T1"] == 1


@pytest.mark.parametrize("route", ["plan", "plain"])
def test_empty_lease_worktree_uses_the_item_tree_snapshot(repo, monkeypatch, route):
    """An empty lease path uses the same item fallback at scan and at final expiry."""
    log, _planned, _ = _expired_plan(repo, monkeypatch)
    previous = fold(log.read_all()).items["T1"]
    created = L._acquire_locked(
        log,
        Config.load(repo),
        "T1",
        holder="current-owner",
        worktree="",
        branch=previous.lease.branch,
        force=True,
    )
    assert created.worktree == ""
    expired_at = time.time() + 20.0
    monkeypatch.setattr(L.time, "time", lambda: expired_at)
    measured_item = fold(log.read_all()).items["T1"]
    assert measured_item.worktree
    assert measured_item.lease is not None
    assert measured_item.state != "done"
    assert not measured_item.lease.live(time.time(), 0), measured_item

    if route == "plan":
        planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
        action = _action(planned.data["found"], "expire")
        rows = SR.apply(repo, log, "recovery-test", [action])
        assert rows[0]["applied"] is True, rows
    else:
        result = REPORTING.recover(repo, apply=True, agent="recovery-test")
        assert result.exit == 0, result.reason
    current = fold(log.read_all()).items["T1"].lease
    assert current.expired_at
    assert len([e for e in log.read_all() if e.kind == "lease.expired"]) == 1


def test_ordinary_abandon_does_not_release_from_an_unverified_stale_snapshot(repo, monkeypatch):
    """Ordinary abandon re-decides ownership instead of releasing an old claim epoch."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    claimed = LC.claim(repo, "T1", agent="old-owner")
    assert claimed.exit == 0, claimed.reason
    current = fold(log.read_all()).items["T1"].lease
    assert L.expire(log, "T1", reason="settle the regression fixture")
    real_state = abandon_ops._abandon_state
    changed = False

    def changing_state(*args):
        nonlocal changed
        context = real_state(*args)
        if not changed:
            changed = True
            acquire_log, cfg, _st = context
            acquired = L._acquire_locked(
                acquire_log,
                cfg,
                "T1",
                holder="new-owner",
                worktree=current.worktree,
                branch=current.branch,
                force=True,
            )
            assert acquired.holder == "new-owner"
        return context

    monkeypatch.setattr(abandon_ops, "_abandon_state", changing_state)
    out = LC.abandon(repo, "T1", reason="ordinary-abandon", agent="operator")

    assert out.exit == 0, out.reason
    assert fold(log.read_all()).items["T1"].lease is None


def test_expiry_fence_reuses_the_decider_supplied_state(repo, monkeypatch):
    """The new fence never folds the whole event log while holding the append lock."""
    log, action, _ = _expired_plan(repo, monkeypatch)
    real_problem = SR._fence_problem
    snapshots = []

    def supplied(repo_, log_, action_, cfg_, *, st):
        snapshots.append(st)
        assert st is not None
        return real_problem(repo_, log_, action_, cfg_, st=st)

    monkeypatch.setattr(SR, "_fence_problem", supplied)
    original_fold = L._fold
    folds = []

    def counted(log_):
        folds.append(log_)
        return original_fold(log_)

    monkeypatch.setattr(L, "_fold", counted)
    monkeypatch.setattr(lease_lifecycle, "_fold", counted)
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is True, rows
    assert len(snapshots) == 1
    assert len(folds) == 1, "nested lifecycle code must not fold inside the append lock"


def test_verified_abandon_reprojects_a_claim_changed_by_followup(repo, monkeypatch):
    """An append-permitted peer claim becomes the owned state; it is never hidden by a mark reset."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    assert LC.claim(repo, "T1", agent="old-owner").exit == 0
    current = fold(log.read_all()).items["T1"].lease
    assert L.expire(log, "T1", reason="settle the projection fixture")
    snapshot = fold(log.read_all())
    snapshot._recovery_log_mark = log.mark()

    def acquire_inside_followup(log_, state, cfg, item, gate=""):
        acquired = L._acquire_locked(
            log_,
            cfg,
            item,
            holder="incoming-owner",
            worktree=current.worktree,
            branch=current.branch,
            force=True,
        )
        assert acquired.holder == "incoming-owner"
        assert state.items[item].lease.holder == "incoming-owner"
        return []

    monkeypatch.setattr(abandon_ops.SF, "settle", acquire_inside_followup)
    with log.transaction():
        out = LC.abandon(
            repo,
            "T1",
            reason="test projection",
            agent="recovery-test",
            verified_state=snapshot,
        )

    assert out.exit == 0, out.reason
    assert fold(log.read_all()).items["T1"].lease is None


def test_verified_state_requires_owned_matching_transaction(repo, monkeypatch):
    """A snapshot supplied without its owning valid transaction cannot close an expiry."""
    log, _action, _ = _expired_plan(repo, monkeypatch)
    snapshot = fold(log.read_all())
    with pytest.raises(lease_lifecycle.LeaseError, match="owning transaction"):
        L.expire(log, "T1", verified_state=snapshot)
    snapshot._recovery_log_mark = "wrong-mark"
    with log.transaction():
        with pytest.raises(lease_lifecycle.LeaseError, match="matching ledger mark"):
            L.expire(log, "T1", verified_state=snapshot)
    assert not fold(log.read_all()).items["T1"].lease.expired_at


def _make_submodule(repo: Path) -> None:
    source = repo / "vendor-src"
    source.mkdir()
    W.git(source, "init", "-q", check=True)
    (source / "file.txt").write_text("original submodule content\n")
    W.git(source, "add", "file.txt", check=True)
    W.git(source, "commit", "-qm", "vendor content", check=True)
    W.git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(source),
        "vendor",
        check=True,
    )
    W.git(repo, "commit", "-qm", "add gitlink", check=True)


def _stale_backlog_plan(repo: Path, special: str = ""):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    W.git(repo, "add", "-A", check=True)
    W.git(repo, "commit", "-qm", "setup", check=True)
    if special == "symlink":
        (repo / "dangling").symlink_to("missing-target-one")
        W.git(repo, "add", "dangling", check=True)
        W.git(repo, "commit", "-qm", "track symlink", check=True)
    elif special == "gitlink":
        _make_submodule(repo)
    claimed = LC.claim(repo, "T1", agent="crashed")
    if special == "gitlink" and claimed.exit != 0:
        assert "submodules that are not usable" in claimed.reason
        initial_tree = Path(repo) / ".ddflow" / "worktrees" / "T1"
        W.git(
            initial_tree,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "update",
            "--init",
            "--recursive",
            check=True,
        )
        claimed = LC.claim(repo, "T1", agent="crashed")
    assert claimed.exit == 0, claimed.reason
    wt = Path(claimed.data["worktree"])
    if special == "symlink":
        (wt / "dangling").unlink()
        (wt / "dangling").symlink_to("missing-target-two")
    elif special == "gitlink":
        W.git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init", check=True)
    released = LC.release(repo, "T1", note="test orphan")
    assert released.exit == 0, released.reason
    log.append("task.added", "T2", {"parent": "P1", "title": "advance", "globs": ["x/*"]})
    W.git(repo, "add", "-A", check=True)
    W.git(repo, "commit", "-qm", "events-only", check=True)
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert planned.exit == 0, planned.reason
    if special == "gitlink":
        return log, wt, None
    return log, wt, _action(planned.data["found"], "abandon_stale_backlog")


@pytest.mark.parametrize("change", ["dirty", "head"])
def test_stale_backlog_is_not_abandoned_after_the_tree_changes(repo, change):
    """New uncommitted files or commits belong to current work, not the old measurement."""
    log, wt, action = _stale_backlog_plan(repo)
    if change == "dirty":
        (wt / "new-work.txt").write_text("created after the recovery scan\n")
    else:
        (wt / "new-work.txt").write_text("committed after the recovery scan\n")
        W.git(wt, "add", "new-work.txt", check=True)
        W.git(wt, "commit", "-qm", "new work", check=True)

    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert "changed" in rows[0]["note"]
    item = fold(log.read_all()).items["T1"]
    assert not item.terminal
    assert (wt / "new-work.txt").exists()


def test_stale_backlog_same_count_content_change_blocks_settlement(repo):
    """File count and HEAD alone must not equate two materially different dirty trees."""
    log, wt, _ = _stale_backlog_plan(repo)
    dirty = wt / "new-work.txt"
    dirty.write_text("content measured by the recovery scan\n")
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    action = _action(planned.data["found"], "abandon_stale_backlog")
    dirty.write_text("different content, same path, same HEAD and same file count\n")
    measured_digest = action.evidence["fence"]["dirty_digest"]
    assert tree_snapshot(repo, str(wt), "")[1] != measured_digest

    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert "tree changed since the recovery scan" in rows[0]["note"]
    assert not fold(log.read_all()).items["T1"].terminal
    assert dirty.read_text() == "different content, same path, same HEAD and same file count\n"


def test_fingerprint_distinguishes_newline_path_sets_with_identical_blob_order(repo):
    """NUL framing prevents distinct newline-containing path sets from sharing a digest."""
    log, wt, _ = _stale_backlog_plan(repo)
    original = {"a": "first blob", "b\nc": "second blob"}
    replacement = {"a\nb": "first blob", "c": "second blob"}
    for name, content in original.items():
        (wt / name).write_text(content)
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    action = _action(planned.data["found"], "abandon_stale_backlog")
    for name in original:
        (wt / name).unlink()
    for name, content in replacement.items():
        (wt / name).write_text(content)

    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert not fold(log.read_all()).items["T1"].terminal
    assert all((wt / name).read_text() == content for name, content in replacement.items())


def test_stale_backlog_change_between_scan_and_fence_blocks_settlement(repo, monkeypatch):
    """The fence must carry the scan's measurement, not a newly replaced post-scan state."""
    log, wt, _ = _stale_backlog_plan(repo)
    dirty = wt / "new-work.txt"
    dirty.write_text("content at the initial recovery measurement\n")
    real_fence = SR.fence_actions

    def change_before_attachment(repo_, state, actions, recoveries):
        assert len(recoveries) == 1
        original = getattr(recoveries[0], "dirty_digest", "")
        dirty.write_text("same-count replacement between scan and attachment\n")
        if original:
            assert recoveries[0].dirty_digest == original
        return real_fence(repo_, state, actions, recoveries)

    monkeypatch.setattr(SR, "fence_actions", change_before_attachment)
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    action = _action(planned.data["found"], "abandon_stale_backlog")
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert not fold(log.read_all()).items["T1"].terminal
    assert dirty.read_text() == "same-count replacement between scan and attachment\n"


def test_stale_backlog_exports_once_before_final_fence_and_settlement(repo, monkeypatch):
    """No second diff may sit between the final measurement and disposal."""
    log, _wt, action = _stale_backlog_plan(repo)
    real_export = SR._salvage_dirty_diff
    calls = []

    def counted(*args):
        calls.append(args)
        return real_export(*args)

    monkeypatch.setattr(SR, "_salvage_dirty_diff", counted)
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is True, rows
    assert len(calls) == 1


def test_stale_backlog_head_change_during_export_blocks_settlement(repo, monkeypatch):
    """The final recheck follows the sole export and sees a newly committed HEAD."""
    log, wt, action = _stale_backlog_plan(repo)
    real_export = SR._salvage_dirty_diff

    def commit_during_export(*args):
        (wt / "new-work.txt").write_text("committed during salvage\n")
        W.git(wt, "add", "new-work.txt", check=True)
        W.git(wt, "commit", "-qm", "new work", check=True)
        return real_export(*args)

    monkeypatch.setattr(SR, "_salvage_dirty_diff", commit_during_export)
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert "tree changed since the recovery scan" in rows[0]["note"]
    assert "HEAD differs" in rows[0]["note"] or "unmerged_commits differs" in rows[0]["note"]
    assert not fold(log.read_all()).items["T1"].terminal
    assert (wt / "new-work.txt").exists()


def _stale_base(wt: Path) -> None:
    (wt / ".ddflow").mkdir(parents=True, exist_ok=True)
    (wt / ".ddflow" / "config.toml").write_text('[worktree]\nbase_ref = "--local"\n')


def test_combined_repair_and_abandon_preserves_the_abandon_fence(repo):
    """Repairs follow the abandon/disposal decision, never replace its fenced measurement."""
    log, wt, _action_from_first_scan = _stale_backlog_plan(repo)
    _stale_base(wt)
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert any(
        row.get("evidence", {}).get("effect") == "abandon_stale_backlog"
        for row in planned.data["found"]
    )
    assert any(
        row.get("evidence", {}).get("effect") == "repair_base_ref" for row in planned.data["found"]
    )

    actions = [RP.Action(**row) for row in planned.data["found"]]
    rows = SR.apply(repo, log, "recovery-test", actions)
    applied = {action.evidence["effect"]: row for action, row in zip(actions, rows, strict=True)}
    assert applied["abandon_stale_backlog"]["applied"] is True, rows
    assert fold(log.read_all()).items["T1"].terminal


def test_apply_requeues_only_the_named_orphan_entry(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    for item in ("T1", "T2"):
        log.append("task.added", item, {"parent": "P1", "title": item, "globs": [f"{item}/*"]})
        entry, added = MQ.add(repo, item, agent="integrator", keep_history=10)
        assert added
        assert MQ.take(repo, entry) is not None
    planned = REPORTING.recover(repo, item="T1", all=True, plan=True, agent="recovery-test")
    action = _action(planned.data["found"], "requeue")

    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is True, rows
    assert MQ.get(repo, "T1").state == MQ.QUEUED
    assert MQ.get(repo, "T2").state == MQ.RUNNING


def test_untracked_embedded_repo_is_never_mistaken_for_a_measured_gitlink(repo):
    """An untracked nested repo must be unknown even when it is internally clean."""
    _log, wt, _planned = _stale_backlog_plan(repo)
    nested = wt / "embedded"
    nested.mkdir()
    W.git(nested, "init", "-q", check=True)
    (nested / "file.txt").write_text("first commit\n")
    W.git(nested, "add", "file.txt", check=True)
    W.git(nested, "commit", "-qm", "first", check=True)
    assert tree_snapshot(repo, str(wt), "")[1] == ""

    (nested / "file.txt").write_text("another nested commit\n")
    W.git(nested, "add", "file.txt", check=True)
    W.git(nested, "commit", "-qm", "second", check=True)
    assert tree_snapshot(repo, str(wt), "")[1] == ""


def test_gitlink_path_globs_cannot_approve_an_untracked_embedded_repo(repo):
    """A literal `vendor[1]` path must not borrow vendor1's tracked gitlink identity."""
    _log, wt, _planned = _stale_backlog_plan(repo)
    tracked = wt / "vendor1"
    tracked.mkdir()
    W.git(tracked, "init", "-q", check=True)
    (tracked / "file.txt").write_text("tracked gitlink content\n")
    W.git(tracked, "add", "file.txt", check=True)
    W.git(tracked, "commit", "-qm", "tracked link", check=True)
    W.git(
        wt,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(tracked),
        "vendor1",
        check=True,
    )
    embedded = wt / "vendor[1]"
    embedded.mkdir()
    W.git(embedded, "init", "-q", check=True)
    (embedded / "file.txt").write_text("untracked embedded content\n")
    W.git(embedded, "add", "file.txt", check=True)
    W.git(embedded, "commit", "-qm", "embedded repo", check=True)

    assertion = W.git(wt, "--literal-pathspecs", "ls-files", "--stage", "--", "vendor[1]")
    assert not assertion.out.startswith("160000 ")
    assert tree_snapshot(repo, str(wt), "")[1] == ""


def test_actual_disposal_after_validation_handles_finished_job_and_new_event(repo):
    """Deferred cleanup uses fresh transactions: job closure, intervening writes and removal."""
    log, _wt, _action = _stale_backlog_plan(repo)
    trail = repo / "disposal-job.log"
    trail.write_text("done\nddflow-job-exit: 0\n")
    log.append(
        "job.started", "J1", {"item": "T1", "command": "x", "pid": 999999, "log": str(trail)}
    )
    snapshot = fold(log.read_all())
    snapshot._recovery_log_mark = log.mark()
    with log.transaction():
        out = LC.abandon(
            repo,
            "T1",
            reason="deferred-disposal regression",
            agent="recovery-test",
            verified_state=snapshot,
        )
    assert out.exit == 0, out.reason
    # A later ordinary append is irrelevant to the old decision snapshot. Disposal must not
    # reject it or try to append through the already-released proof wrapper.
    log.append("phase.added", "PX", {"title": "interleaved after settlement"})
    snapshot._deferred_disposal()

    events = list(log.read_all())
    assert any(event.kind == "job.ended" and event.subject == "J1" for event in events)
    assert any(event.kind == "worktree.removed" and event.subject == "T1" for event in events)


def test_missing_disposal_continuation_is_a_loud_failure(repo, monkeypatch):
    """A nonconforming producer can never make missing cleanup look like a successful abandon."""
    log, _wt, action = _stale_backlog_plan(repo)
    monkeypatch.setattr(
        abandon_ops,
        "_abandon_outcome",
        lambda *args, **kwargs: abandon_ops.O.Outcome(kind="item.abandoned", data={}),
    )
    rows = SR.apply(repo, log, "recovery-test", [action])

    assert rows[0]["applied"] is False, rows
    assert "disposal continuation" in rows[0]["note"]
    # The lifecycle event has already settled, but this is NOT a silently successful recovery:
    # recovery reports an explicit failure and requires inspection rather than claiming cleanup.
    assert fold(log.read_all()).items["T1"].terminal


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
    monkeypatch.setattr(SR, "kill_switch", lambda *_: True)
    monkeypatch.setattr(
        SR, "_one_safe", lambda *args: effects.append(args) or {"item": "wrong", "applied": True}
    )

    rows = SR.apply(repo, log, "recovery-test", actions)

    assert [row["item"] for row in rows] == ["repair-item", "abandon-item"]
    assert effects == []
    assert all(row["applied"] is False for row in rows)
