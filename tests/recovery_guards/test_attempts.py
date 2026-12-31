"""Deadline, bounded-attempt and clock-port regression tests for recovery guards."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_recovery_guards import _iso, _pg, _recover_cfg, _resume
from test_recovery_safe_pass import _expired_plan

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api.reporting import recovery as REPORTING
from ddflow.core import recovery_plan as RP
from ddflow.core.clock import iso_at
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import recovery as SR
from ddflow.services import recovery_guards as GUARDS
from ddflow.services.leases.common import record_expiry_attempt


def test_equal_default_grace_and_failure_window_accumulate_by_deadline(repo):
    log = _pg(repo)
    for item, at in (("first", 100.0), ("second", 110.0), ("third", 120.0)):
        _resume(log, item, f"lease-{item}", at)
        _resume(log, item, f"lease-{item}", at)
    assert SR.attempt_counts(log) == {"first": 1, "second": 1, "third": 1}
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
    applied = REPORTING.recover(repo, apply=True, agent="recovery-test", owners="any")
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
    result = REPORTING.recover(repo, apply=True, agent="guard-test", owners="any")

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
    result = REPORTING.recover(repo, apply=True, agent="guard-test", owners="any", clock=clock)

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


def test_evidence_shapes_are_distinct_and_mixups_fail_clearly(repo):
    log = _pg(repo)
    cfg = _recover_cfg(repo, max_attempts=1)
    with pytest.raises(TypeError, match="attempt evidence"):
        SR._attempt_stop(log, "T1", cfg, "recovery-test", attempt_evidence=SR._guard_evidence(log))
    assert SR._attempt_stop(log, "T1", cfg, "recovery-test", attempt_evidence={}) == {}
    with pytest.raises(TypeError, match="guard evidence"):
        SR.guard_facts(log, cfg, guard_evidence={})
    assert SR.guard_facts(log, cfg, guard_evidence=({}, {}), now=1)["undated_items"] == []
    for bad in ((), {}):  # every reader of a handed snapshot refuses it the same way
        with pytest.raises(TypeError, match="guard evidence"):
            SR.operator_plan([], log, cfg, "reader", guard_evidence=bad)
        with pytest.raises(TypeError, match="guard evidence"):
            SR.attempt_counts(log, guard_evidence=bad)


def test_guarded_expiry_has_a_docstring():
    assert REPORTING._guarded_expiry.__doc__


@pytest.mark.parametrize(("auto", "expected"), [("safe", 1), ("propose", 0), ("operator", 0)])
def test_after_effects_run_only_in_safe_mode(repo, auto, expected):
    log = _pg(repo)
    calls = []
    cfg = _recover_cfg(repo, auto=auto)
    SR.apply(repo, log, "recovery-test", [], cfg, after_effects=lambda: calls.append(1))
    assert len(calls) == expected


def test_one_plan_folds_the_log_once_for_its_guards(repo, monkeypatch):
    """The plan `delta` and `digest` read asks for attempts three times (B508bbe50f6): the kill
    switch, the counts and the operator plan. One fold serves them."""
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    state = fold(log.read_all())
    folds = []
    real = GUARDS.fold
    monkeypatch.setattr(GUARDS, "fold", lambda *a, **k: folds.append(1) or real(*a, **k))

    facts, _recoveries, _actions = REPORTING.plan_actions(
        repo, log, _recover_cfg(repo), state, "reader"
    )

    assert facts.attempts == {"T1": 1}
    assert len(folds) == 1, f"{len(folds)} folds for one plan"


def test_shared_guard_evidence_is_read_again_once_the_log_grows(repo):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    assert SR.attempt_counts(log) == {"T1": 1}
    EventLog(repo, "another").append("recovery.resumed", "T2", {"lease": "second", "at": _iso(110)})
    assert SR.attempt_counts(log) == {"T1": 1, "T2": 1}


def test_a_plan_judges_one_snapshot_however_often_the_log_grows(repo, monkeypatch):
    log = _pg(repo)
    _resume(log, "T1", "first", 100)
    state = fold(log.read_all())
    other = EventLog(repo, "another")
    folds, grown = [], []
    real_fold, real_triage = GUARDS.fold, RP.triage
    real_counts = SR.attempt_counts
    monkeypatch.setattr(GUARDS, "fold", lambda *a, **k: folds.append(1) or real_fold(*a, **k))

    def counts_after_another_writer(*a, **k):
        grown.append(other.append("recovery.resumed", "T2", {"lease": "x", "at": _iso(110)}))
        return real_counts(*a, **k)

    monkeypatch.setattr(SR, "attempt_counts", counts_after_another_writer)
    monkeypatch.setattr(RP, "triage", real_triage)

    facts, _recoveries, _actions = REPORTING.plan_actions(
        repo, log, _recover_cfg(repo), state, "reader"
    )

    assert grown and len(folds) == 1, f"{len(folds)} folds while the log grew"
    assert facts.attempts == {"T1": 1}


def test_the_evidence_a_pass_hands_over_wins_over_an_older_folded_state(repo, monkeypatch):
    log = _pg(repo)
    seen = []
    state = fold(log.read_all())
    state._recovery_attempt_evidence = {"T1": {"old": 100.0}}
    newer = ({"T1": {"old": 100.0, "new": 110.0}}, {})
    monkeypatch.setattr(
        GUARDS, "_attempt_stop", lambda *a, **k: seen.append(k["attempt_evidence"]) or {}
    )
    action = SimpleNamespace(item="T1", evidence={"effect": "expire"})

    SR.operator_plan([action], log, _recover_cfg(repo), "reader", state=state, guard_evidence=newer)

    assert seen == [newer[0]]
