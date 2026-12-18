"""The safe recovery pass, started by itself from SessionStart and `brief` (AR-safe-pass-trigger).

It applies only the three bookkeeping effects -- ``job_end``, ``record_unavailable`` and
``requeue`` -- in a detached, bounded process: no lease, tree or branch changes, and the start
never waits for it. Every repository here is pytest's disposable fixture.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import jobs as J
from ddflow.services import leases as L
from ddflow.services import mergequeue as MQ
from ddflow.services import recovery as SR
from ddflow.services import recovery_trigger as RTR
from ddflow.services.gates import running as RUN


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _init(repo: Path, **recover) -> EventLog:
    run_cli(repo, "init")
    if recover:
        cfg = repo / ".ddflow" / "config.toml"
        lines = "".join(f"{k} = {v}\n" for k, v in recover.items())
        cfg.write_text(cfg.read_text() + f"\n[recover]\n{lines}")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    return log


def _dead_job(log: EventLog, jid: str = "J1") -> None:
    log.append(
        "job.started",
        jid,
        {"item": "T1", "pid": _dead_pid(), "host": J.host(), "log": "", "proc_start": "0"},
    )


def _start(repo: Path) -> bool:
    st = fold(EventLog(repo, "seed").read_all(), strict=False)
    return RTR.start(repo, st=st, cfg=Config.load(repo), agent="a")


def _ends(log: EventLog) -> list[str]:
    return [e.subject for e in log.read_all() if e.kind == "job.ended"]


def _wait(pred, seconds: float = 60.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def _marker(repo: Path, gate: str = "unit_tests") -> None:
    import json

    m = RUN.mark_started(repo, "T1", gate)
    assert m is not None
    data = json.loads(Path(m.path).read_text())
    data["pid"], data["pid_start"] = _dead_pid(), "0"
    Path(m.path).write_text(json.dumps(data))


def test_session_start_ends_a_dead_job(repo):
    log = _init(repo)
    _dead_job(log)
    code, _out, err = run_cli(repo, "hooks", "session-start")
    assert code == 0, err
    assert _wait(lambda: _ends(log) == ["J1"]), "the dead job stayed unended"


def test_brief_starts_the_pass_but_a_dry_run_does_not(repo, monkeypatch):
    log = _init(repo)
    _dead_job(log)
    started = []
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: started.append(a) or True)
    assert LC.brief(repo, agent="a", dry_run=True).exit == 0
    assert started == []
    assert LC.brief(repo, agent="a").exit == 0
    assert len(started) == 1


def test_start_returns_without_waiting_for_the_pass(repo):
    log = _init(repo)
    _dead_job(log)
    # The child needs the append lock to record anything: while this test holds it, a start
    # that waited for the pass would never return.
    with log.transaction():
        began = time.monotonic()
        assert _start(repo) is True
        assert time.monotonic() - began < 10.0
        assert _ends(log) == []
    assert _wait(lambda: _ends(log) == ["J1"])


def test_nothing_owed_starts_no_process(repo, monkeypatch):
    _init(repo)
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: pytest.fail("spawned for nothing"))
    assert _start(repo) is False


def test_starts_are_throttled(repo, monkeypatch):
    log = _init(repo)
    _dead_job(log)
    started = []
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: started.append(a) or True)
    assert _start(repo) is True
    assert _start(repo) is False
    assert len(started) == 1


def test_two_concurrent_passes_apply_once(repo):
    log = _init(repo)
    for n in range(3):
        _dead_job(log, f"J{n}")
    code = (
        "import sys; from ddflow.services import recovery_trigger as R; "
        "R.run_pass(__import__('pathlib').Path(sys.argv[1]), agent='a')"
    )
    both = [subprocess.Popen([sys.executable, "-c", code, str(repo)]) for _ in range(2)]
    assert [p.wait(timeout=120) for p in both] == [0, 0]
    assert sorted(_ends(log)) == ["J0", "J1", "J2"]


def test_a_pass_another_one_holds_applies_nothing(repo):
    log = _init(repo)
    _dead_job(log)
    with RTR.trigger_lock(repo) as held:
        assert held
        report = RTR.run_pass(repo, agent="a")
    assert report["stopped"] and _ends(log) == []


@pytest.mark.parametrize(
    "recover", [{"auto": '"propose"'}, {"enabled": "false"}, {"trigger_max_actions": 0}]
)
def test_config_switches_apply_nothing(repo, monkeypatch, recover):
    log = _init(repo, **recover)
    _dead_job(log)
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: pytest.fail("spawned"))
    assert _start(repo) is False
    assert RTR.run_pass(repo, agent="a")["applied"] == []
    assert _ends(log) == []


def test_the_kill_switch_file_applies_nothing(repo, monkeypatch):
    log = _init(repo)
    _dead_job(log)
    SR.kill_switch_path(repo).parent.mkdir(parents=True, exist_ok=True)
    SR.kill_switch_path(repo).write_text("")
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: pytest.fail("spawned"))
    assert _start(repo) is False
    report = RTR.run_pass(repo, agent="a")
    assert report["applied"] == [] and "recovery.stop" in report["stopped"]
    assert _ends(log) == []


def test_the_action_cap_holds(repo):
    log = _init(repo, trigger_max_actions=2)
    for n in range(5):
        _dead_job(log, f"J{n}")
    report = RTR.run_pass(repo, agent="a")
    assert len(report["applied"]) == 2 and report["left"] == 3
    assert len(_ends(log)) == 2


def test_the_time_budget_holds(repo):
    log = _init(repo, trigger_budget_s=0)
    _dead_job(log)
    report = RTR.run_pass(repo, agent="a")
    assert report["applied"] == [] and report["left"] == 1
    assert _ends(log) == []


def test_a_dry_run_appends_nothing(repo):
    log = _init(repo)
    _dead_job(log)
    _marker(repo)
    before = log.mark()
    report = RTR.run_pass(repo, agent="a", dry_run=True)
    assert sorted(report["planned"]) == ["job_end:T1", "record_unavailable:T1"]
    assert report["applied"] == [] and log.mark() == before


def test_a_dead_gate_run_and_an_orphaned_queue_entry_are_settled(repo):
    log = _init(repo)
    _marker(repo)
    entry, _added = MQ.add(repo, "T1", agent="a", keep_history=5)
    entry.state = MQ.RUNNING
    MQ.save(repo, entry)
    report = RTR.run_pass(repo, agent="a")
    assert len(report["applied"]) == 2, report
    gate = fold(log.read_all(), strict=False).items["T1"].gates["unit_tests"]
    assert gate.outcome == "unavailable"
    assert MQ.get(repo, "T1").state == MQ.QUEUED


def test_no_lease_is_measured_or_changed(repo, monkeypatch):
    log = _init(repo)
    claimed = LC.claim(repo, "T1", agent="gone")
    assert claimed.exit == 0, claimed.reason
    _dead_job(log)
    later = time.time() + 10_000_000.0
    monkeypatch.setattr(L.time, "time", lambda: later)
    monkeypatch.setattr(L, "scan", lambda *a, **k: pytest.fail("the lease sweep ran"))
    monkeypatch.setattr(L, "expire", lambda *a, **k: pytest.fail("a lease was expired"))
    RTR.run_pass(repo, agent="a")
    item = fold(log.read_all(), strict=False).items["T1"]
    assert item.lease is not None and item.lease.holder == "gone"
    assert Path(claimed.data["worktree"]).is_dir()
    assert _ends(log) == ["J1"]


def test_a_recorded_expiry_is_not_owed_again(repo):
    """A lapsed claim is owed until its expiry is on record; after that it is settled, or
    every later start would spawn a pass and record the expiry again."""
    log = _init(repo)
    assert LC.claim(repo, "T1", agent="gone").exit == 0
    cfg = Config.load(repo)
    later = time.time() + 10_000_000.0
    assert RTR.pending(repo, fold(log.read_all(), strict=False), cfg, later)
    log.append("lease.expired", "T1", {})
    st = fold(log.read_all(), strict=False)
    assert st.items["T1"].lease is not None
    assert not RTR.pending(repo, st, cfg, later)


def test_an_entry_a_live_integrator_holds_is_not_planned(repo):
    _init(repo)
    entry, _added = MQ.add(repo, "T1", agent="a", keep_history=5)
    entry.state = MQ.RUNNING
    MQ.save(repo, entry)
    with MQ.integrator(repo, agent="peer") as held:
        assert held
        assert RTR.run_pass(repo, agent="a")["planned"] == []


def test_the_detached_entry_writes_one_line_and_refuses_bad_arguments(repo, capsys):
    import json

    log = _init(repo)
    _dead_job(log)
    assert RTR.main([str(repo), "a"]) == 0
    assert json.loads(capsys.readouterr().out)["planned"] == ["job_end:T1"]
    assert RTR.main([]) == 2


def test_the_cap_holds_over_two_dead_gate_runs_of_one_item(repo):
    log = _init(repo, trigger_max_actions=1)
    _marker(repo, "unit_tests")
    _marker(repo, "ci")
    report = RTR.run_pass(repo, agent="a")
    gates = fold(log.read_all(), strict=False).items["T1"].gates
    assert len(gates) == 1 and report["left"] == 1, (report, sorted(gates))
