"""An agent needs no heartbeat loop (LK-auto-heartbeat-2, D-lease-lifecycle-automation-accepted-2026-11-11):
`gate run` and `merge` renew the caller's lease themselves while they run; the refusal of a
process-killing command points at `ddflow doctor` for the loops that outlive their item.

What already shipped before this item and is pinned elsewhere: a `heartbeat` for a finished or
released item is a successful no-op and `doctor` lists the heartbeat processes of finished items
(tests/test_auto_heartbeat_doctor.py); `review`, `ci run` and `pins regenerate` renew
(tests/test_long_op_renew.py, tests/test_lease_keep_long_commands.py)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow import api
from ddflow.adapters import proc_server as PS
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import forbidden as FB
from ddflow.services import leases as L

TTL_S = 6


def _git(*a: str) -> None:
    subprocess.run(["git", *a], check=True, capture_output=True)


def _renewals(repo: Path, agent: str = "worker") -> int:
    return sum(1 for e in EventLog(repo, agent).read_all() if e.kind == "lease.renewed")


def _claimed(repo: Path, monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    run_cli(repo, "init")
    seed = EventLog(repo, "seed")
    seed.append("phase.added", "P1", {"title": "p"})
    seed.append("task.added", "T1", {"parent": "P1", "title": "T1", "globs": ["a.py"]})
    for key, value in (
        ("lease.ttl_s", str(TTL_S)),
        ("lease.grace_s", "0"),
        ("lease.heartbeat_s", "1"),
        ("lease.renew_log_min_s", "0"),
    ):
        assert run_cli(repo, "config", key, value)[0] == 0
    out = LC.claim(repo, "T1", agent="worker")
    assert out.exit == 0, out.reason
    wt = Path(out.data["worktree"])
    (wt / "a.py").write_text("x = 1\n")
    _git("-C", str(wt), "add", "-A")
    _git("-C", str(wt), "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-qm", "w")
    return wt


def _lease_live(repo: Path, at: float) -> bool:
    st = fold(EventLog(repo, "worker").read_all())
    lease = st.items["T1"].lease
    return lease is not None and lease.live(at, 0)


def _long_gate(repo: Path, monkeypatch) -> tuple[FakeClock, list[bool]]:
    """Run the real polling loop against a fake subprocess and clock.

    B05184ee527: observations use simulated gate time, not whenever a loaded host schedules
    an assertion after a subprocess returns. Only the process/watcher adapters are fake: the
    production runner must still call ``on_tick``, and each renewal observes the lease first.
    """
    assert run_cli(repo, "config", "gate.unit_tests.command", ": fake-long-gate")[0] == 0
    # Start where the claim's lease was last renewed, not at `time.time()`: claim and config subprocesses
    # run in real time, and on a loaded host they can take longer than TTL_S, so a clock that
    # starts "now" would find the lease already lapsed before the first renewal.
    lease = fold(EventLog(repo, "worker").read_all()).items["T1"].lease
    assert lease is not None
    clock = FakeClock(wall=lease.renewed_at)
    monkeypatch.setattr(time, "time", clock.wall)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    live_before_renewal: list[bool] = []
    real_renew = L.renew

    def observed_renew(*args, **kwargs):
        live_before_renewal.append(_lease_live(repo, clock.wall()))
        return real_renew(*args, **kwargs)

    class LongProcess:
        pid = 424242
        returncode = None
        calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls > 2 * TTL_S + 1:
                self.returncode = 0
                return "", ""
            clock.advance(1)
            raise subprocess.TimeoutExpired("fake-long-gate", timeout)

    process = LongProcess()
    real_popen = PS._proc.popen

    def popen(*args, **kwargs):
        if args and args[0] == ": fake-long-gate":
            return process
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(L, "renew", observed_renew)
    monkeypatch.setattr(PS, "_start_watcher", lambda *_a, **_k: None)
    monkeypatch.setattr(PS, "_arm_watcher", lambda *_args: None)
    monkeypatch.setattr(PS, "_note_cost", lambda *_args: None)
    monkeypatch.setattr(PS._proc, "popen", popen)
    monkeypatch.setattr(PS._proc, "kill_group", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(PS, "_drain", lambda *_args: ("", ""))
    return clock, live_before_renewal


def test_a_long_gate_keeps_its_lease_with_no_external_heartbeat(repo, monkeypatch):
    """Acceptance: the gate outlives the lease TTL twice over and the lease is still live at
    its end. (Already true on main before this item; it pins the contract.)"""
    _claimed(repo, monkeypatch)
    clock, live_before_renewal = _long_gate(repo, monkeypatch)
    before = _renewals(repo)
    out = api.gate_run(repo, "T1", "unit_tests", agent="worker")
    assert out.exit == 0, out.reason
    assert _renewals(repo) >= before + 2
    assert live_before_renewal and all(live_before_renewal), live_before_renewal
    assert _lease_live(repo, clock.wall()), "the gate ran past the TTL and the lease lapsed"


def test_a_slow_setup_before_the_gate_does_not_lapse_the_lease(repo, monkeypatch):
    """Bfin1-heartbeat-setup-ttl: a loaded host that spends more than the TTL between claim and
    the gate (simulated by a real-time offset) must not make the fixture see a dead lease."""
    _claimed(repo, monkeypatch)
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + TTL_S + 1)
    host_now = time.time()  # what the fixture would read as "now" if it asked the host clock
    clock, live_before_renewal = _long_gate(repo, monkeypatch)
    # The offset is real: the host clock now reads more than a TTL past the claim, yet the
    # simulated gate starts inside the lease, whatever `time.time()` says at fixture time.
    lease = fold(EventLog(repo, "worker").read_all()).items["T1"].lease
    assert lease is not None and host_now - lease.renewed_at > TTL_S
    assert clock.wall() - lease.renewed_at < TTL_S
    out = api.gate_run(repo, "T1", "unit_tests", agent="worker")
    assert out.exit == 0, out.reason
    assert live_before_renewal and all(live_before_renewal), live_before_renewal
    assert _lease_live(repo, clock.wall())


def test_the_same_gate_lets_the_lease_lapse_when_the_renewal_is_off(repo, monkeypatch):
    """The test above can fail: with `lease.renew_long_commands` off nothing renews."""
    _claimed(repo, monkeypatch)
    assert run_cli(repo, "config", "lease.renew_long_commands", "false")[0] == 0
    clock, live_before_renewal = _long_gate(repo, monkeypatch)
    api.gate_run(repo, "T1", "unit_tests", agent="worker")
    assert not live_before_renewal
    assert not _lease_live(repo, clock.wall())


def test_no_renewal_happens_after_the_command_ended(repo, monkeypatch):
    _claimed(repo, monkeypatch)
    assert run_cli(repo, "config", "gate.unit_tests.command", "true")[0] == 0
    run_cli(repo, "gate", "run", "T1", "unit_tests", "--agent", "worker")
    after = _renewals(repo)
    time.sleep(2.5)  # more than two heartbeat_s: a leftover renewer would have written one
    assert _renewals(repo) == after


def test_merge_renews_the_callers_lease_before_it_lands(repo, monkeypatch):
    """Fails on the unfixed code: `merge` never asked for a renewal."""
    _claimed(repo, monkeypatch)
    assert run_cli(repo, "config", "lease.release_at_merge", "false")[0] == 0
    before = _renewals(repo)
    out = LC.merge(repo, "T1", agent="worker", force=True)
    assert out.exit == 0, out.reason
    assert _renewals(repo) > before


def test_a_merge_by_someone_who_holds_no_lease_renews_nothing(repo, monkeypatch):
    _claimed(repo, monkeypatch)
    before = _renewals(repo, "worker")
    LC.merge(repo, "T1", agent="stranger", force=True)
    assert _renewals(repo, "worker") == before


def test_the_refusal_of_a_process_kill_points_at_doctor_for_heartbeat_loops():
    """Fails on the unfixed code: the refusal named no way to find a stale loop."""
    for word in ("pkill", "killall"):
        r = FB.check(f"{word} -f heartbeat", Config(), env={}, cwd="/nonexistent")
        assert r is not None and "ddflow doctor" in r.instead, word
