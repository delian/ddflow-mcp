"""Regression tests for DX-recovery-guards: real limits, attempts and lifecycle guards."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_recovery_safe_pass import _expired_plan

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import lifecycle as LC
from ddflow.api.reporting import recovery as REPORTING
from ddflow.config import Config
from ddflow.core import recovery_plan as RP
from ddflow.core.clock import iso_at
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services import recovery as SR
from ddflow.services.leases.common import record_expiry_attempt


def _recover_cfg(repo: Path, **overrides):
    cfg = SimpleNamespace(**vars(Config.load(repo)))
    knobs = {
        "enabled": True,
        "auto": "safe",
        "max_attempts": 1,
        "abandon_stale_behind": 7,
        "grace_s": 100,
        "breaker_failures": 2,
        "breaker_window_s": 300,
    }
    knobs.update(overrides)
    cfg.recover = SimpleNamespace(**knobs)
    return cfg


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def _resume(log: EventLog, item: str, event_id: str, at: float) -> None:
    log.append("recovery.resumed", item, {"lease": event_id, "at": _iso(at)})


def _pg(rep):
    q = EventLog(rep, "seed")
    q.append("phase.added", "P1", {"title": "p"})
    q.append("task.added", "T1", {"parent": "P1", "title": "t"})
    return q


def test_limits_are_read_from_existing_config(repo, monkeypatch):
    run_cli(repo, "init")
    configured = _recover_cfg(repo)
    log = EventLog(repo, "seed")
    state = fold(log.read_all())
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, configured, state))
    seen = []
    original = RP.triage

    def capture(facts, now, limits):
        seen.append(limits)
        return original(facts, now, limits)

    monkeypatch.setattr(REPORTING.RP, "triage", capture)
    run_result = REPORTING.recover(repo, all=True, plan=True, agent="inspect")
    assert (
        run_result.exit == 2
    )  # no fixture work to recover; this is the documented nothing outcome
    assert seen[0].max_attempts == 1
    assert seen[0].abandon_stale_behind == 7


def test_recover_section_file_and_defaults(repo):
    run_cli(repo, "init")
    path = repo / ".ddflow" / "config.toml"
    with path.open("a") as out:
        out.write(
            "\n[recover]\nmax_attempts = 9\nabandon_stale_behind = 6\ngrace_s = 45\n"
            'breaker_failures = 4\nbreaker_window_s = 90\nauto = "propose"\nenabled = false\n'
        )
    cfg = Config.load(repo).recover
    assert (cfg.max_attempts, cfg.abandon_stale_behind, cfg.grace_s) == (9, 6, 45)
    assert (cfg.breaker_failures, cfg.breaker_window_s, cfg.auto, cfg.enabled) == (
        4,
        90,
        "propose",
        False,
    )
    default = Config().recover
    assert (default.max_attempts, default.grace_s, default.breaker_failures) == (2, 3600, 3)
    assert (default.breaker_window_s, default.abandon_stale_behind) == (3600, 0)
    assert default.enabled is True and default.auto == "safe"
    templates = (
        Path(__file__).resolve().parents[1] / "ddflow" / "templates" / "upgrade" / "unreleased"
    )
    fragment = list(templates.glob("knob_added.recover.*.toml"))
    assert len(fragment) == 1
    body = fragment[0].read_text()
    for knob in (
        "enabled",
        "auto",
        "max_attempts",
        "grace_s",
        "breaker_failures",
        "breaker_window_s",
        "abandon_stale_behind",
    ):
        assert knob in body


def test_attempt_fold_dedupes_resume_identity_and_ignores_jobs(repo):
    log = _pg(repo)
    for _ in range(2):
        _resume(log, "T1", "lease-e1", 100)
    other = "lease-e1"
    for _ in range(2):
        log.append("lease.expired", "T1", {"event": other})
    log.append("job.ended", "J1", {"exit_code": 0})
    _resume(log, "T1", "lease-e1", 105)  # duplicate apply after the old expiry is migrated
    _resume(log, "T1", "lease-e2", 110)
    assert SR.attempt_counts(log) == {"T1": 2}
    assert fold(log.read_all()).__dict__.get("recovery_attempts") == {
        "T1": {"lease-e1": 100, "lease-e2": 110}
    }


def test_unavailable_is_not_progress_but_real_gate_outcomes_count(repo):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    _resume(log, "T2", "second", 100)
    for item in ("T1", "T2"):
        log.append("gate.unavailable", item, {"at": _iso(150)})
    cfg = _recover_cfg(repo, breaker_failures=2, grace_s=100, breaker_window_s=300)

    assert SR.breaker_open(log, cfg, now=250) is True

    log.append("gate.failed", "T1", {"at": _iso(190)})
    log.append("worktree.merged", "T2", {"at": _iso(190)})
    assert SR.breaker_open(log, cfg, now=250) is False


def test_progress_grace_and_breaker_window_deadlines(repo):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    _resume(log, "T2", "second", 110)
    cfg = _recover_cfg(repo)
    assert SR.breaker_open(log, cfg, now=150) is False
    assert SR.breaker_open(log, cfg, now=300) is True  # both grace deadlines passed
    log.append("gate.passed", "T1", {"gate": "implement", "at": _iso(150)})
    assert SR.breaker_open(log, cfg, now=300) is False  # progress, not a clean/healthy claim
    log.append("gate.passed", "T2", {"gate": "implement", "at": _iso(160)})
    assert SR.breaker_open(log, cfg, now=300) is False
    assert SR.breaker_open(log, cfg, now=500) is False  # stale failures age out of the window
    # Outcomes are supplied through events, not by pretending it was healthy earlier.


def test_unmeasurable_failure_never_becomes_healthy_after_grace(repo):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    log.append("job.ended", "J1", {"exit_code": 0})
    cfg = _recover_cfg(repo, breaker_failures=1)
    assert SR.breaker_open(log, cfg, now=100) is False
    assert SR.breaker_open(log, cfg, now=201) is True
    assert SR.breaker_open(log, cfg, now=399) is True


def test_cap_is_per_item_and_other_chains_still_progress():
    def row(item):
        return {
            "item": item,
            "kind": "expired_lease",
            "holder": "fixture-owner",
            "code_behind": 0,
            "behind": 0,
            "unmerged_commits": 0,
            "salvageable": True,
        }

    actions = RP._recovery_actions(
        RP.Facts(recoveries=(row("T1"), row("T2")), attempts={"T1": 1, "T2": 0}),
        RP.Limits(max_attempts=1),
    )
    assert {a.cls: a.item for a in actions} == {RP.OPERATOR: "T1", RP.SAFE_AUTO: "T2"}
    assert actions[0].item == "T1" and actions[1].item == "T2"


def test_disabled_and_propose_modes_never_apply_safe_action(repo):
    log = _pg(repo)
    action = RP.Action(
        "T1", RP.SAFE_AUTO, "expire", "expire fixture", evidence={"effect": "expire"}
    )
    for cfg in (_recover_cfg(repo, enabled=False), _recover_cfg(repo, auto="propose")):
        rows = SR.apply(repo, log, "probe", [action], cfg)
        assert rows[0]["applied"] is False
        if cfg.recover.auto == "propose":
            assert "propose is shown only" in rows[0]["note"]
        else:
            assert "kill switch" in rows[0]["note"]
        assert not any(e.kind == "lease.expired" for e in log.read_all())
    # The kill file's pre-existing emergency behavior remains intact as well.
    marker = repo / ".ddflow" / "local" / "recovery.stop"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("stop\n")
    assert SR.kill_switch(repo, _recover_cfg(repo)) is True


def test_plain_apply_when_disabled_keeps_lease_and_emits_stop_reason(repo, monkeypatch):
    """Non-plan `recover --apply`: recover.enabled=false is a real refusal, not a missing marker excuse."""
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo, enabled=False)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 3
    assert result.data["paused"] is True
    assert result.data["stop_reason"] == "recover.enabled=false"
    assert not fold(log.read_all()).items["T1"].lease.expired_at
    assert not any(e.kind in {"lease.expired", "recovery.resumed"} for e in log.read_all())


def _gone_orphan(repo, monkeypatch, *, extra_expired=False):
    log, _action, claimed = _expired_plan(repo, monkeypatch)
    if extra_expired:
        log.append("task.added", "T2", {"parent": "P1", "title": "expired", "globs": ["src/*"]})
        LC.claim(repo, "T2", agent="second-owner")
        monkeypatch.setattr(L.time, "time", lambda: datetime.now(UTC).timestamp() + 500)
    assert L.release(log, "T1", holder="old-owner")
    W.git(repo, "worktree", "remove", "--force", claimed.data["worktree"], check=True)
    cfg = _recover_cfg(repo)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))
    return log


def test_cleanup_failure_keeps_committed_expiry(repo, monkeypatch):
    log = _gone_orphan(repo, monkeypatch, extra_expired=True)

    def fail_record(*_args, **_kwargs):
        raise OSError("cleanup log unavailable")

    monkeypatch.setattr(REPORTING, "record_item_removed", fail_record)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 1, result.data
    assert result.data["cleanup_error"].startswith("failed:")
    assert result.data["paused"] is False
    assert any(row["item"] == "T2" and row["applied"] for row in result.data["applied_rows"])
    assert any(event.kind == "lease.expired" and event.subject == "T2" for event in log.read_all())


def test_gone_orphan_cleanup_runs_under_owned_recovery_lock(repo, monkeypatch):
    log = _gone_orphan(repo, monkeypatch)
    original = REPORTING.record_item_removed
    locked = False
    seen = []

    @contextlib.contextmanager
    def owned_pass(_repo):
        nonlocal locked
        locked = True
        try:
            yield True
        finally:
            locked = False

    def observe(log_, item):
        seen.append(locked)
        return original(log_, item)

    monkeypatch.setattr(SR, "pass_lock", owned_pass)
    monkeypatch.setattr(REPORTING, "record_item_removed", observe)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 0, result.data
    assert seen == [True]
    assert any(event.kind == "worktree.removed" for event in log.read_all())


@pytest.mark.parametrize("contention", ["flock", "stop"])
def test_gone_orphan_cleanup_does_not_escape_refusal(repo, monkeypatch, contention):
    log = _gone_orphan(repo, monkeypatch)

    @contextlib.contextmanager
    def contested_pass(_repo):
        if contention == "stop":
            marker = repo / ".ddflow" / "local" / "recovery.stop"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        yield contention == "stop"

    monkeypatch.setattr(SR, "pass_lock", contested_pass)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    expected = (
        "recovery.stop present in .ddflow/local"
        if contention == "stop"
        else "another recovery pass holds the flock; nothing ran here"
    )
    assert result.exit == 3, result.data
    assert result.data["paused"] is True
    assert result.data["stop_reason"] == expected
    assert not any(event.kind == "worktree.removed" for event in log.read_all())


def test_proposal_before_stop_does_not_claim_effects_have_run(repo, monkeypatch):
    log = _pg(repo)
    actions = [
        RP.Action("proposal", RP.PROPOSE, "show", "show", 0, {"effect": "resume"}),
        RP.Action("safe", RP.SAFE_AUTO, "expire", "expire", 0, {"effect": "probe"}),
    ]

    @contextlib.contextmanager
    def held_lock(_repo):
        yield True

    monkeypatch.setattr(SR, "pass_lock", held_lock)
    monkeypatch.setattr(SR, "kill_switch", lambda *_args, **_kwargs: True)

    rows = SR.apply(repo, log, "recovery-test", actions)

    assert rows[0]["applied"] is False
    assert rows[1]["note"] == "the kill switch is on: nothing ran"


def test_early_circuit_refusal_uses_the_same_clock(repo, monkeypatch):
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    _resume(log, "T1", "old-attempt", 100)
    cfg = _recover_cfg(repo, breaker_failures=1, grace_s=100, breaker_window_s=300)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    result = REPORTING.recover(repo, apply=True, agent="guard-test", clock=FakeClock(wall=250))

    assert result.exit == 3, result.data
    assert result.data["paused"] is True
    assert result.data["stop_reason"] == "circuit-breaker open"
    assert not any(event.kind == "lease.expired" for event in log.read_all())


def test_plain_apply_flock_contention_is_refused(repo, monkeypatch):
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    @contextlib.contextmanager
    def busy(_repo):
        yield False

    monkeypatch.setattr(SR, "pass_lock", busy)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 3
    assert result.data["paused"] is True
    assert "another recovery pass holds the flock" in result.data["stop_reason"]
    assert result.data["applied_rows"][0]["coordination"] == "flock_busy"
    assert not fold(log.read_all()).items["T1"].lease.expired_at


def test_plain_apply_reuses_loaded_snapshot_when_item_arrives(repo, monkeypatch):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    _, cfg, st = REPORTING._load(repo, "guard-test")
    seen = []
    original_scan = REPORTING.L.scan

    def observe_scan(*args, **kwargs):
        seen.append(kwargs.get("state"))
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(REPORTING.L, "scan", observe_scan)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, st))
    log.append("task.added", "T-new", {"parent": "P1", "title": "new lease", "globs": ["src/*"]})
    LC.claim(repo, "T-new", agent="old-owner")
    monkeypatch.setattr(L.time, "time", lambda: datetime.now(UTC).timestamp() + 500)

    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert seen and all(state is st for state in seen)
    assert result.exit in {0, 2}, result.data
    assert not any(event.kind == "recovery.resumed" for event in log.read_all())


def test_plain_apply_mid_pass_stop_has_real_cause(repo, monkeypatch):
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    @contextlib.contextmanager
    def stop_after_precheck(_repo):
        marker = repo / ".ddflow" / "local" / "recovery.stop"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        yield True

    monkeypatch.setattr(SR, "pass_lock", stop_after_precheck)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 3, result.data
    assert result.data["paused"] is True
    assert result.data["stop_reason"] == "recovery.stop present in .ddflow/local"
    assert not fold(log.read_all()).items["T1"].lease.expired_at


def test_read_only_all_has_optional_coordination_status(repo, monkeypatch):
    _log, _action, _claimed = _expired_plan(repo, monkeypatch)

    result = REPORTING.recover(repo, all=True, agent="guard-test")
    assert result.exit == 0, result.data
    assert result.data["applied"] is False
    assert result.data["coordination"] == ""


def test_undated_resume_is_operator_review_not_an_ordinary_claim(repo, monkeypatch):
    def row(item, **changes):
        measured = {
            "item": item,
            "kind": "expired_lease",
            "holder": "old-owner",
            "adopted": False,
            "salvageable": False,
            "dirty_files": 0,
            "unmerged_commits": 0,
            "behind": 0,
            "code_behind": 0,
            "worktree": ".ddflow/worktrees/T1",
            "age_s": 100,
        }
        measured.update(changes)
        return measured

    log = _pg(repo)
    undated = Event(
        kind="recovery.resumed", subject="T1", lamport=100, data={"lease": "legacy"}, ts=""
    )
    events = [*log.read_all(), undated]
    monkeypatch.setattr(log, "read_all", lambda: events)
    cfg = _recover_cfg(repo, max_attempts=2)
    facts = RP.Facts(
        recoveries=(row("T1", adopted=True, salvageable=True, dirty_files=1), row("T2")),
        dead=(),
        jobs=(),
        queue=(),
        attempts=SR.attempt_counts(log),
    )
    actions = RP.triage(facts, 0, RP.Limits(max_attempts=2))
    by_item = {action.item: action for action in actions}
    assert by_item["T1"].cls == RP.PROPOSE
    assert by_item["T1"].evidence["effect"] == "resume"

    clock = FakeClock(wall=170)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)
    planned = SR.operator_plan(actions, log, cfg, "recovery-test", state=fold(events))
    by_item = {action.item: action for action in planned}

    assert by_item["T1"].cls == RP.OPERATOR
    detail = by_item["T1"].evidence["operator_action"]
    assert detail["kind"] == "undated_evidence_review"
    assert detail["resumer"] == "recovery-test"
    assert detail["next_action"] == "ddflow recover T1 --all --plan"
    assert detail["deadline"] == iso_at(clock.wall())
    assert detail["retry_budget"] == 0
    assert by_item["T2"].cls == RP.SAFE_AUTO
    applied = {row["item"]: row for row in SR.apply(repo, log, "recovery-test", planned, cfg)}
    assert applied["T1"]["applied"] is False
    assert applied["T1"]["note"].startswith("operator")


def test_plain_apply_propose_and_zero_cap_never_expire(repo, monkeypatch):
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo, auto="propose")
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))
    proposed = REPORTING.recover(repo, apply=True, agent="guard-test")
    assert proposed.exit == 0
    assert proposed.data["paused"] is False
    assert (
        proposed.data["stop_reason"]
        == 'recover.auto="propose" (actions shown, no automatic effects applied)'
    )
    assert proposed.data["plan_actions"]
    assert all(row["cls"] == "propose" for row in proposed.data["plan_actions"])
    non_auto = SR.constrain_actions([_action], _recover_cfg(repo, auto="operator"), repo)
    assert len(non_auto) == 1
    assert all(a.cls == RP.OPERATOR for a in non_auto)
    assert not fold(log.read_all()).items["T1"].lease.expired_at

    capped_cfg = _recover_cfg(repo, max_attempts=0)
    monkeypatch.setattr(
        REPORTING,
        "_load",
        lambda _repo, _agent: (log, capped_cfg, fold(log.read_all())),
    )
    capped = REPORTING.recover(repo, apply=True, agent="guard-test")
    assert capped.exit == 0
    assert any(row["cls"] == "operator" for row in capped.data.get("plan_actions", []))
    assert not any(e.kind in {"lease.expired", "recovery.resumed"} for e in log.read_all())
    assert not fold(log.read_all()).items["T1"].lease.expired_at


@pytest.mark.parametrize("behind_limit", [0, 7])
def test_plain_apply_expires_a_clean_expired_lease_instead_of_abandoning(
    repo, monkeypatch, behind_limit
):
    """Neither default nor configured stale-backlog diversion may replace plain expiry."""
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    log.append("task.added", "T2", {"parent": "P1", "title": "events", "globs": ["x/*"]})
    W.git(repo, "add", "-A", check=True)
    W.git(repo, "commit", "-qm", "events-only", check=True)
    cfg = _recover_cfg(repo, abandon_stale_behind=behind_limit)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    result = REPORTING.recover(repo, apply=True, agent="guard-test")
    assert result.exit == 0, result.reason
    assert any(event.kind == "lease.expired" for event in log.read_all())
    assert fold(log.read_all()).items["T1"].lease.expired_at
    assert not fold(log.read_all()).items["T1"].terminal
    assert sum(event.kind == "recovery.resumed" for event in log.read_all()) == 1

    REPORTING.recover(repo, apply=True, agent="guard-test")
    assert SR.attempt_counts(log) == {"T1": 1}


def test_plain_triage_does_not_convert_expiry_to_stale_abandonment():
    facts = RP.Facts(
        recoveries=(
            {
                "item": "T1",
                "kind": "expired_lease",
                "holder": "old-owner",
                "adopted": False,
                "salvageable": False,
                "dirty_files": 0,
                "unmerged_commits": 0,
                "behind": 1,
                "code_behind": 0,
                "age_s": 100,
                "worktree": "wt",
            },
        ),
        dead=(),
        jobs=(),
        queue=(),
        attempts={},
    )
    limits = RP.Limits(abandon_stale_behind=0)
    assert RP._stale_backlog(facts.recoveries[0], limits)
    assert RP.triage(facts, 0, limits)[0].evidence["effect"] == "abandon_stale_backlog"

    action = RP.triage(facts, 0, limits, allow_abandon=False)[0]
    assert action.cls == RP.SAFE_AUTO
    assert action.evidence["effect"] == "expire"


def test_equal_default_grace_and_failure_window_accumulate_by_deadline(repo):
    log = _pg(repo)
    for item, at in (("first", 100.0), ("second", 110.0), ("third", 120.0)):
        _resume(log, item, f"lease-{item}", at)
        _resume(log, item, f"lease-{item}", at)
    cfg = _recover_cfg(repo, grace_s=3600, breaker_window_s=3600, breaker_failures=3)

    assert SR.breaker_open(log, cfg, now=3650) is False
    assert SR.breaker_open(log, cfg, now=3730) is True
    assert SR.breaker_open(log, cfg, now=7450) is False


def test_cap_exhaustion_returns_bounded_operator_action(repo, monkeypatch):
    log, action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo, max_attempts=1)
    expired_time = action.evidence["fence"]["renewed_at"] + 11.0
    clock = FakeClock(wall=expired_time)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)

    first = SR.apply(repo, log, "recovery-test", [action], cfg)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    second = SR.apply(repo, log, "recovery-test", [action], cfg)

    assert first[0]["applied"] is True, first
    assert second[0]["applied"] is False, second
    detail = second[0]["operator_action"]
    assert detail["kind"] == "resume_decision"
    assert detail["resumer"] == "recovery-test"
    assert detail["next_action"] == "ddflow claim T1 --approval request"
    assert detail["deadline"] == iso_at(expired_time + 100.0)
    assert detail["retry_budget"] == 0
    assert detail["attempts"] == detail["max_attempts"] == 1
    assert planned.data["operator_actions"]["T1"] == detail
    assert SR.attempt_counts(log)["T1"] == 1


def test_undated_recovery_scopes_review_to_the_item(repo, monkeypatch):
    log, action, _claimed = _expired_plan(repo, monkeypatch)
    imported = Event(
        kind="recovery.resumed",
        subject="T1",
        lamport=100,
        data={"lease": "undated-legacy"},
        ts="",
    )
    events = [*log.read_all(), imported]
    monkeypatch.setattr(log, "read_all", lambda: events)
    cfg = _recover_cfg(repo, breaker_failures=1)
    clock = FakeClock(wall=action.evidence["fence"]["renewed_at"] + 11.0)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)

    assert SR.guard_facts(log, cfg)["undated_items"] == ["T1"]
    assert SR.attempt_counts(log)["T1"] == 1
    assert SR.breaker_open(log, cfg, now=clock.wall() + 500) is False
    assert SR.stop_reason(repo, cfg, log) == ""
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(events)))
    planned = REPORTING.recover(repo, all=True, plan=True, agent="recovery-test")
    assert planned.data["operator_actions"]["T1"]["kind"] == "undated_evidence_review"
    row = SR.apply(repo, log, "recovery-test", [action], cfg)[0]

    assert row["applied"] is False, row
    detail = row["operator_action"]
    assert detail["kind"] == "undated_evidence_review"
    assert detail["resumer"] == "recovery-test"
    assert detail["next_action"] == "ddflow recover T1 --all --plan"
    assert detail["deadline"] == iso_at(clock.wall())
    assert detail["retry_budget"] == 0
    applied = REPORTING.recover(repo, apply=True, agent="recovery-test")
    assert applied.data["operator_actions"]["T1"] == detail
    persisted = EventLog(repo, "observer").read_all()
    assert not fold(persisted).items["T1"].lease.expired_at


def test_marker_failure_reports_committed_expiry(repo, monkeypatch):
    log, action, _claimed = _expired_plan(repo, monkeypatch)

    def fail_marker(*_args, **_kwargs):
        raise OSError("marker log unavailable")

    monkeypatch.setattr(SR, "_record_expiry_attempt", fail_marker)
    rows = SR.apply(repo, log, "recovery-test", [action], _recover_cfg(repo))

    assert rows[0]["applied"] is True, rows
    assert rows[0]["note"].startswith("failed:")
    assert fold(log.read_all()).items["T1"].lease.expired_at
    assert sum(event.kind == "lease.expired" for event in log.read_all()) == 1
    assert not any(event.kind == "recovery.resumed" for event in log.read_all())


def test_plain_apply_reports_safe_step_failure(repo, monkeypatch):
    log, _action, _claimed = _expired_plan(repo, monkeypatch)
    cfg = _recover_cfg(repo)
    monkeypatch.setattr(REPORTING, "_load", lambda _repo, _agent: (log, cfg, fold(log.read_all())))

    def fail_safe_step(*_args, **_kwargs):
        raise RuntimeError("guarded probe")

    monkeypatch.setattr(SR, "_one_safe", fail_safe_step)
    result = REPORTING.recover(repo, apply=True, agent="guard-test")

    assert result.exit == 1, result
    assert result.data["applied_rows"][0]["applied"] is False
    assert result.data["applied_rows"][0]["note"].startswith("failed:")


def test_attempt_guard_uses_verified_state_without_refolding(repo, monkeypatch):
    log = _pg(repo)
    _resume(log, "T1", "already-attempted", 100)
    state = SR._decision_state(log)
    cfg = _recover_cfg(repo, max_attempts=1)

    def refuse_reread():
        raise AssertionError("cap evaluation reread the log")

    monkeypatch.setattr(log, "read_all", refuse_reread)
    row = SR._attempt_stop(log, "T1", cfg, "recovery-test", state=state)
    assert row["operator_action"]["kind"] == "resume_decision"
    assert row["operator_action"]["attempts"] == 1


def test_operator_deadline_uses_latest_attempt_not_read_clock(repo, monkeypatch):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    _resume(log, "T1", "second", 110)
    clock = FakeClock(wall=170)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)

    row = SR._attempt_stop(
        log,
        "T1",
        _recover_cfg(repo, max_attempts=2),
        "recovery-test",
        state=SR._decision_state(log),
    )
    assert row["operator_action"]["deadline"] == iso_at(210)


def test_safe_apply_reuses_evidence_under_recovery_lock(repo, monkeypatch):
    log = _pg(repo)
    _resume(log, "T1", "lease-history", 100)
    clock = FakeClock(wall=100)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)
    events = log.read_all()
    reads = 0

    def counted_read():
        nonlocal reads
        reads += 1
        return events

    monkeypatch.setattr(log, "read_all", counted_read)
    actions = [
        RP.Action(f"T{i}", RP.SAFE_AUTO, "probe", "probe", 0, {"effect": "probe"}) for i in range(2)
    ]
    cfg = _recover_cfg(repo, breaker_failures=1)
    rows = SR.apply(repo, log, "recovery-test", actions, cfg)

    assert len(rows) == 2
    assert reads == 1
    clock.advance(110)
    assert SR.stop_reason(repo, cfg, log) == "circuit-breaker open"
    assert reads == 1


def test_guard_evaluation_reads_event_log_once(repo, monkeypatch):
    log = _pg(repo)
    for item, at in (("T1", 100), ("T2", 110), ("T3", 120)):
        _resume(log, item, f"lease-{item}", at)
    events = log.read_all()
    reads = 0

    def counted_read():
        nonlocal reads
        reads += 1
        return events

    monkeypatch.setattr(log, "read_all", counted_read)
    SR.guard_facts(log, _recover_cfg(repo), now=500)
    assert reads == 1


def test_two_argument_kill_switch_reads_repository_breaker(repo, monkeypatch):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    _resume(log, "T2", "second", 110)
    cfg = _recover_cfg(repo, breaker_failures=1)
    assert SR.breaker_open(log, cfg, now=300)
    clock = FakeClock(wall=300)
    monkeypatch.setattr(SR.CLOCK, "wall", clock.wall)

    assert SR.kill_switch(repo, cfg) is True


def test_record_resume_deduplicates_existing_legacy_expiry(repo):
    log = _pg(repo)
    log.append("lease.expired", "T1", {"event": "legacy-lease", "at": _iso(100)})
    clock = FakeClock(wall=1_000_000)

    assert SR.record_resume(log, "T1", "legacy-lease", clock=clock) is False
    assert not any(event.kind == "recovery.resumed" for event in log.read_all())
    assert SR._attempts(log.read_all())["T1"]["legacy-lease"] == 100.0
    assert SR.attempt_counts(log) == {"T1": 1}


def test_record_resume_uses_the_supplied_clock_port(repo):
    log = _pg(repo)
    clock = FakeClock(wall=1_000_000)

    assert SR.record_resume(log, "T1", "clock-port", clock=clock) is True
    resumed = [event for event in log.read_all() if event.kind == "recovery.resumed"]
    assert len(resumed) == 1
    assert resumed[0].data["at"] == iso_at(clock.wall())


def test_decision_state_reuses_fold_for_legacy_attempts(repo, monkeypatch):
    log = _pg(repo)
    log.append("lease.expired", "T1", {"event": "legacy-lease", "at": _iso(100)})

    def forbid_second_fold():
        raise AssertionError("legacy recovery history was folded a second time")

    monkeypatch.setattr(SR, "_attempts", lambda _events: forbid_second_fold())
    state = SR._decision_state(log)
    assert state._recovery_attempt_evidence["T1"]["legacy-lease"] == 100.0


def test_expiry_attribution_accepts_legacy_event_id(repo):
    log = _pg(repo)
    log.append("lease.expired", "T1", {"at": _iso(100)})
    legacy_event = log.read_all()[-1].id

    assert record_expiry_attempt(log, "T1", legacy_event, clock=FakeClock(wall=1_000_000)) is False
    assert not any(event.kind == "recovery.resumed" for event in log.read_all())
    assert SR._attempts(log.read_all())["T1"][legacy_event] == 100.0


def test_record_resume_rejects_missing_lease_identity(repo):
    log = _pg(repo)
    with pytest.raises(ValueError, match=r"nonempty lease\.event"):
        SR.record_resume(log, "T1", "")
    assert SR.attempt_counts(log) == {}


def test_recover_uses_one_protocol_clock_through_plan_and_apply(repo, monkeypatch):
    log, action, _claimed = _expired_plan(repo, monkeypatch)
    clock = FakeClock(wall=action.evidence["fence"]["renewed_at"] + 500_000)

    def unexpected_default():
        raise AssertionError("the default clock bypassed the caller-supplied clock")

    monkeypatch.setattr(REPORTING, "CLOCK", type("DefaultClock", (), {"wall": unexpected_default}))
    result = REPORTING.recover(repo, apply=True, agent="guard-test", clock=clock)

    assert result.exit == 0, result.data
    assert result.data["applied_rows"][0]["applied"] is True
    resumed = next(event for event in log.read_all() if event.kind == "recovery.resumed")
    assert resumed.data["at"] == iso_at(clock.wall())


def test_apply_writes_resume_time_from_clock_port(repo, monkeypatch):
    log, action, _claimed = _expired_plan(repo, monkeypatch)
    clock = FakeClock(wall=action.evidence["fence"]["renewed_at"] + 500_000)
    rows = SR.apply(repo, log, "recovery-test", [action], _recover_cfg(repo), clock=clock)
    resumed = [event for event in log.read_all() if event.kind == "recovery.resumed"]

    assert rows[0]["applied"] is True
    assert len(resumed) == 1
    assert resumed[0].data["at"] == iso_at(clock.wall())


def test_guard_and_operator_deadline_accept_clock_port(repo):
    log = _pg(repo)
    _resume(log, "T1", "lease-history", 100)
    cfg = _recover_cfg(repo, breaker_failures=1)
    clock = FakeClock(wall=220)

    assert SR.stop_reason(repo, cfg, log, clock=clock) == "circuit-breaker open"


def test_safe_apply_records_each_resume_once(repo):
    log = _pg(repo)
    first = SR.record_resume(log, "T1", "lease-e1")
    second = SR.record_resume(log, "T1", "lease-e1")

    assert first is True and second is False
    assert [e.kind for e in log.read_all()].count("recovery.resumed") == 1
    assert SR.attempt_counts(log) == {"T1": 1}
