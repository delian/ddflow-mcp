"""A lease that lapsed and was renewed is in the lease snapshot again
(B-revived-lease-stays-out-of-the-lease-snapshot).

A rebuild leaves a lapsed lease out. Its renewal then named a lease the snapshot did not hold and was
passed over, for good: the lane's hook knew of no lease, and in a worktree of ddflow the guard on
unreviewed code found no lane and refused `ci` every write.
"""

import json

import pytest
from conftest import run_cli
from test_lease_snapshot import _claimed

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.infra.log import EventLog
from ddflow.services import leases as LS
from ddflow.services.enforce import hooksnap as H
from ddflow.services.leases import snapshot as S


def _left_out(repo) -> dict:
    """A snapshot that is current and holds no T1, as a rebuild made it while T1 had lapsed; the
    entry T1 had."""
    entry = dict(_claimed(repo).leases["T1"])
    path = H.path_of(repo)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["data"]["leases"].pop("T1")
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert H.read(repo).status == H.OK and "T1" not in H.read(repo).leases
    return entry


def _renew(repo, entry: dict, item: str = "T1", **more) -> None:
    data = {"at": CLOCK.wall(), "holder": entry["holder"], **more}
    EventLog(repo, entry["holder"]).append("lease.renewed", item, data)


@pytest.fixture
def folds(monkeypatch) -> list:
    """Each rebuild from the whole log."""
    seen, real = [], S.from_log
    monkeypatch.setattr(S, "from_log", lambda *a: seen.append(1) or real(*a))
    return seen


def test_a_renewal_brings_the_lease_back_whole(repo, folds):
    entry = _left_out(repo)
    _renew(repo, entry)
    back = H.read(repo).leases["T1"]
    assert {**back, "renewed_at": 0} == {**entry, "renewed_at": 0}, "its worktree and globs too"
    assert back["renewed_at"] >= entry["renewed_at"]
    _renew(repo, entry)
    assert len(folds) == 1, "the next renewal finds it there"


def test_so_does_the_next_lease_event_after_a_renewal_it_never_saw(repo, monkeypatch):
    """Another writer's renewal reaches the snapshot with the event that follows it."""
    entry = _left_out(repo)
    with monkeypatch.context() as quiet:
        quiet.setattr("ddflow.infra.log._eventlog.APPEND_HOOKS", [])
        _renew(repo, entry)
    assert "T1" not in H.read(repo).leases
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "b.py")
    assert run_cli(repo, "claim", "T2")[0] == 0
    assert set(H.read(repo).leases) == {"T1", "T2"}


def test_a_renewal_of_what_is_over_brings_nothing_back(repo):
    entry = dict(_claimed(repo).leases["T1"])
    assert run_cli(repo, "release", "T1")[0] == 0
    _renew(repo, entry)
    assert "T1" not in H.read(repo).leases


def test_ddflow_writes_no_renewal_of_a_released_lease(repo, folds):
    """Each would cost a rebuild that finds nothing: nobody writes one."""
    holder = _claimed(repo).leases["T1"]["holder"]
    assert run_cli(repo, "heartbeat", "T1")[0] == 0, "it works while the lease is held"
    assert run_cli(repo, "release", "T1")[0] == 0
    folds.clear()
    for _ in range(3):
        assert not LS.renew(EventLog(repo, holder), "T1")
        code, out, err = run_cli(repo, "heartbeat", "T1")
        assert code == 0 and "nothing to renew" in out, (code, out, err)
    kinds = [e.kind for e in EventLog(repo, "probe").read_all() if e.subject == "T1"]
    assert "lease.renewed" not in kinds[kinds.index("lease.released") :] and folds == []
