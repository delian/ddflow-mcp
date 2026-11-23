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
from _wait import scaled
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import forbidden as FB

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


def _lease_live(repo: Path) -> bool:
    st = fold(EventLog(repo, "worker").read_all())
    lease = st.items["T1"].lease
    return lease is not None and lease.live(time.time(), 0)


def _long_gate(repo: Path) -> None:
    """A gate that runs until two full TTLs have passed since the claim: a fake 'ten minute'
    gate at a short TTL. Nothing but the command's own keeper renews meanwhile."""
    st = fold(EventLog(repo, "worker").read_all())
    until = int(st.items["T1"].lease.renewed_at) + 2 * TTL_S + 1
    ceiling = int(scaled(60) / 0.1)
    cmd = (
        f"n=0; while [ $(date +%s) -lt {until} ] && [ $n -lt {ceiling} ]; "
        "do sleep 0.1; n=$((n+1)); done"
    )
    assert run_cli(repo, "config", "gate.unit_tests.command", cmd)[0] == 0


def test_a_long_gate_keeps_its_lease_with_no_external_heartbeat(repo, monkeypatch):
    """Acceptance: the gate outlives the lease TTL twice over and the lease is still live at
    its end. (Already true on main before this item; it pins the contract.)"""
    _claimed(repo, monkeypatch)
    _long_gate(repo)
    before = _renewals(repo)
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests", "--agent", "worker")
    assert code == 0, (out, err)
    assert _renewals(repo) >= before + 2
    assert _lease_live(repo), "the gate ran past the TTL and the lease lapsed"


def test_the_same_gate_lets_the_lease_lapse_when_the_renewal_is_off(repo, monkeypatch):
    """The test above can fail: with `lease.renew_long_commands` off nothing renews."""
    _claimed(repo, monkeypatch)
    assert run_cli(repo, "config", "lease.renew_long_commands", "false")[0] == 0
    _long_gate(repo)
    run_cli(repo, "gate", "run", "T1", "unit_tests", "--agent", "worker")
    assert not _lease_live(repo)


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
