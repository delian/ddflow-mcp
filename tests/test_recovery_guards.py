"""Regression tests for DX-recovery-guards: real limits, attempts and lifecycle guards."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli

from ddflow.api.reporting import recovery as REPORTING
from ddflow.config import Config
from ddflow.core import recovery_plan as RP
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import recovery as SR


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


def test_safe_apply_records_each_resume_once(repo):
    log = _pg(repo)
    first = SR.record_resume(log, "T1", "lease-e1")
    second = SR.record_resume(log, "T1", "lease-e1")

    assert first is True and second is False
    assert [e.kind for e in log.read_all()].count("recovery.resumed") == 1
    assert SR.attempt_counts(log) == {"T1": 1}
