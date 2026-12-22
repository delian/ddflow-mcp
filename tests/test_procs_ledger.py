"""The process ledger (PROC-ledger-reaper): who ddflow started, as a pure function of the log.

Everything runs on fake `ProcControl` processes; no real process is started or signalled.
"""

from __future__ import annotations

import pytest

from ddflow.adapters.fakes.proccontrol import FakeProcControl
from ddflow.adapters.proccontrol import ProcState
from ddflow.core.events import Event
from ddflow.services.procs import ledger as L
from ddflow.services.procs import model as M

KINDS = ("proc.started", "proc.ended", "proc.reaped")


class Recorder:
    """A log that only remembers what was appended (the shape `ledger` and `reaper` write to)."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def append(self, kind, subject, data=None, **_):
        ev = Event(kind, subject, dict(data or {}), ts=f"2026-12-21T10:00:{len(self.events):02d}Z")
        self.events.append(ev)
        return ev


def _table(*procs: ProcState) -> FakeProcControl:
    return FakeProcControl(list(procs), boot="boot-1")


def _worker() -> ProcState:
    return ProcState(500, "9000", ("python", "gate.py"), 500, 400)


def test_identity_is_boot_pid_start_never_the_pid_alone():
    a = M.identity("boot-1", 500, "9000")
    assert a == M.identity("boot-1", 500, "9000")
    assert a.startswith("PR-") and len(a) == 15
    assert (
        len(
            {
                a,
                M.identity("boot-2", 500, "9000"),
                M.identity("boot-1", 500, "9001"),
                M.identity("boot-1", 501, "9000"),
            }
        )
        == 4
    )


def test_record_started_writes_what_the_kernel_says_not_what_the_caller_claims():
    log, table = Recorder(), _table(_worker(), ProcState(400, "8000", ("ddflow",), 400, 1))
    entry = L.record_started(
        log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="lane-a", owner_pid=400,
        item="X-1", unit="ddflow-job-1.scope", group=True, cwd="/tmp/w", epoch=3,
    )  # fmt: skip
    (ev,) = log.events
    assert ev.kind == "proc.started" and ev.subject == entry.id == M.identity("boot-1", 500, "9000")
    assert ev.data["argv"] == ["python", "gate.py"] and ev.data["start"] == "9000"
    assert ev.data["boot_id"] == "boot-1" and ev.data["pgid"] == 500
    assert (ev.data["owner"], ev.data["owner_pid"], ev.data["lifetime"]) == (
        "lane-a",
        400,
        "ephemeral",
    )


def test_a_process_that_is_not_there_is_refused_not_recorded():
    log = Recorder()
    with pytest.raises(L.LedgerError):
        L.record_started(log, _table(), 500, kind="gate", lifetime=M.EPHEMERAL, owner="a")
    assert log.events == []


def test_an_unknown_lifetime_or_kind_is_refused():
    t = _table(_worker())
    with pytest.raises(L.LedgerError):
        L.record_started(Recorder(), t, 500, kind="gate", lifetime="forever", owner="a")
    with pytest.raises(L.LedgerError):
        L.record_started(Recorder(), t, 500, kind="", lifetime=M.EPHEMERAL, owner="a")


def test_the_owner_pair_is_read_from_the_kernel_when_the_owner_pid_is_given():
    owner = ProcState(400, "8000", ("ddflow",), 400, 1)
    log, table = Recorder(), _table(_worker(), owner)
    L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a", owner_pid=400)
    assert log.events[0].data["owner_start"] == "8000"


def test_entries_fold_started_ended_and_reaped():
    log, table = Recorder(), _table(_worker())
    e = L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a")
    got = L.entries(log.events)[e.id]
    assert (got.state, got.pid, got.argv, got.kind) == (
        "running",
        500,
        ("python", "gate.py"),
        "gate",
    )
    L.record_ended(log, e.id, reason="finished")
    ended = L.entries(log.events)[e.id]
    assert (ended.state, ended.reason) == ("ended", "finished")
    log.append("proc.reaped", e.id, {"result": "terminated", "sig": 15, "reason": "owner gone"})
    assert L.entries(log.events)[e.id].state == "reaped"


def test_a_later_record_of_an_unknown_process_creates_nothing():
    log = Recorder()
    log.append("proc.ended", "PR-unknown", {"reason": "x"})
    log.append("proc.reaped", "PR-unknown", {"result": "gone"})
    assert L.entries(log.events) == {}


def test_a_restarted_record_of_the_same_identity_is_one_entry():
    log, table = Recorder(), _table(_worker())
    a = L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a")
    b = L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a")
    assert a.id == b.id and len(L.entries(log.events)) == 1


def test_the_kinds_are_declared_and_fold_strictly_through_a_real_log(tmp_path):
    from ddflow.core.model import fold, known_kinds
    from ddflow.infra.log import EventLog

    assert set(KINDS) <= set(known_kinds())
    log, table = EventLog(tmp_path, agent_id="lane-a"), _table(_worker())
    e = L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a")
    L.record_ended(log, e.id, reason="finished")
    log.append("proc.reaped", e.id, {"result": "gone", "sig": 0, "reason": "x"})
    fold(log.read_all(), strict=True)
    assert L.entries(log.read_all())[e.id].state == "reaped"


def test_register_takes_a_descendant_of_the_caller_or_its_parent_and_refuses_the_rest():
    me = ProcState(4242, "1", ("ddflow", "procs"), 4242, 4000)  # FakeProcControl.own == 4242
    shell = ProcState(4000, "2", ("bash",), 4000, 1)
    child = ProcState(600, "3", ("job",), 600, 4000)  # started by the caller's shell
    grand = ProcState(601, "4", ("job-child",), 600, 600)
    stranger = ProcState(700, "5", ("someone-elses",), 700, 1)
    table = _table(me, shell, child, grand, stranger)
    log = Recorder()
    for pid in (600, 601):
        e = L.register(log, table, pid, kind="job", lifetime=M.EPHEMERAL, owner="lane-a")
        assert e.pid == pid
    for pid in (700, 4242, 4000, 1, 99999):
        with pytest.raises(L.LedgerError):
            L.register(log, table, pid, kind="job", lifetime=M.EPHEMERAL, owner="lane-a")
    assert len(log.events) == 2


def test_naming_an_owner_does_not_vouch_for_a_process():
    table = _table(ProcState(4242, "1", ("me",), 4242, 1), ProcState(800, "6", ("owner",), 800, 1),
                   ProcState(801, "7", ("kid",), 800, 800))  # fmt: skip
    with pytest.raises(L.LedgerError):
        L.register(
            Recorder(), table, 801, kind="job", lifetime=M.EPHEMERAL, owner="o", owner_pid=800
        )
