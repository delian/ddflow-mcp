"""The reaper (PROC-ledger-reaper): ownership, never pattern, decides what is stopped.

The four spec cases first: a ledgered orphan is reaped; a lookalike that is not in the ledger is
only listed; a recycled pid with another start time is never signalled; a live owner's process
is never reaped. All on `FakeProcControl` and a fake clock: nothing real is signalled.
"""

from __future__ import annotations

import signal

from _cli_helpers import person_sets

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.adapters.fakes.proccontrol import FakeProcControl
from ddflow.adapters.proccontrol import ProcState
from ddflow.adapters.procscan import ProcInfo
from ddflow.core import clock as CK
from ddflow.core.events import Event
from ddflow.services.procs import ledger as L
from ddflow.services.procs import model as M
from ddflow.services.procs import reaper as R

T0 = CK.epoch("2026-12-21T10:00:00Z")  # the Recorder's first timestamp
OWNER = ProcState(400, "8000", ("ddflow", "lane"), 400, 1)
WORKER = ProcState(500, "9000", ("python", "gate.py"), 500, 400)


class Recorder:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def append(self, kind, subject, data=None, **_):
        ev = Event(kind, subject, dict(data or {}), ts=f"2026-12-21T10:00:{len(self.events):02d}Z")
        self.events.append(ev)
        return ev


def _world(*, lifetime=M.EPHEMERAL, owner_alive=True, group=True, stubborn=()):
    """A ledger holding WORKER owned by OWNER; the owner is alive or already gone."""
    table = FakeProcControl([OWNER, WORKER], stubborn=set(stubborn))
    log = Recorder()
    entry = L.record_started(
        log, table, 500, kind="gate", lifetime=lifetime, owner="lane-a", owner_pid=400, group=group
    )
    if not owner_alive:
        table.table.pop(400)
    return log, table, FakeClock(wall=T0 + 5), entry


def _reap(log, table, clock, **policy):
    return R.reap(log, table, clock, R.Policy(**policy), L.entries(log.events).values())


def test_a_ledgered_orphan_is_reaped_term_first_by_its_group():
    log, table, clock, entry = _world(owner_alive=False)
    (out,) = _reap(log, table, clock)
    assert out.result == R.TERMINATED and out.entry.id == entry.id
    assert table.signals == [(500, signal.SIGTERM, True)]
    assert table.inspect(500) is None
    assert L.entries(log.events)[entry.id].state == "reaped"
    assert [e.kind for e in log.events][-1] == "proc.reaped"


def test_a_process_that_ignores_term_is_killed_after_the_grace_and_reverified():
    log, table, clock, _entry = _world(owner_alive=False, stubborn=[500])
    (out,) = _reap(log, table, clock, grace_s=2.0)
    assert out.result == R.KILLED
    assert [s[1] for s in table.signals] == [signal.SIGTERM, signal.SIGKILL]
    assert sum(clock.slept) >= 2.0 - 1e-9 and sum(clock.slept) <= 2.0 + 0.5


def test_a_live_owner_protects_its_process():
    log, table, clock, _ = _world(owner_alive=True)
    assert _reap(log, table, clock) == []
    assert table.signals == [] and table.inspect(500) == WORKER


def test_an_owner_with_a_recycled_pid_is_a_dead_owner_but_the_worker_is_still_checked():
    log, table, clock, _entry = _world(owner_alive=True)
    table.table[400] = ProcState(400, "8888", ("unrelated",), 400, 1)  # same pid, new life
    (out,) = _reap(log, table, clock)
    assert out.result == R.TERMINATED


def test_a_recycled_worker_pid_is_never_signalled_and_is_marked_ended():
    log, table, clock, entry = _world(owner_alive=False)
    table.table[500] = ProcState(500, "9999", ("someone", "else"), 500, 1)
    (out,) = _reap(log, table, clock)
    assert out.result == R.RECYCLED and table.signals == []
    assert L.entries(log.events)[entry.id].state == "ended"


def test_a_changed_argv_with_the_same_start_is_reported_never_signalled():
    log, table, clock, entry = _world(owner_alive=False)
    table.table[500] = ProcState(500, "9000", ("other",), 500, 400)
    (out,) = _reap(log, table, clock)
    assert out.result == R.MISMATCH and table.signals == []
    assert L.entries(log.events)[entry.id].state == "running"


def test_a_process_already_gone_is_just_closed():
    log, table, clock, entry = _world(owner_alive=False)
    table.table.pop(500)
    (out,) = _reap(log, table, clock)
    assert out.result == R.GONE and table.signals == []
    assert L.entries(log.events)[entry.id].state == "ended"


def test_another_boot_means_the_process_is_gone_and_nothing_is_signalled():
    log, table, clock, _entry = _world(owner_alive=False)
    table.boot = "boot-2"  # the machine restarted; the same pid and start now mean nothing
    (out,) = _reap(log, table, clock)
    assert out.result == R.GONE and table.signals == []


def test_never_this_process_nor_its_group_nor_pid_one():
    table = FakeProcControl(
        [ProcState(4242, "1", ("me",), 4242, 1), ProcState(77, "1", ("peer",), 4242, 1)],
        own=4242,
        own_group=4242,
    )
    log = Recorder()
    L.record_started(log, table, 4242, kind="gate", lifetime=M.EPHEMERAL, owner="x", owner_pid=0)
    L.record_started(
        log, table, 77, kind="gate", lifetime=M.EPHEMERAL, owner="x", owner_pid=0, group=True
    )
    clock = FakeClock(wall=T0 + 5)
    # with no owner they are only candidates once old enough
    outs = R.reap(
        log,
        table,
        clock,
        R.Policy(max_age_s=1.0),
        L.entries(log.events).values(),
        now=clock.wall() + 10,
    )
    assert {o.result for o in outs} == {R.REFUSED} and table.signals == []


def test_a_group_signal_is_only_used_when_the_group_is_still_the_recorded_one():
    log, table, clock, _entry = _world(owner_alive=False, group=True)
    table.table[500] = ProcState(500, "9000", ("python", "gate.py"), 123, 400)  # moved group
    (out,) = _reap(log, table, clock)
    assert out.result == R.TERMINATED
    assert table.signals[0] == (500, signal.SIGTERM, False), "the pid alone, not a group it left"


def test_durable_and_shared_daemon_outlive_their_owner_until_max_age():
    for lifetime in (M.DURABLE, M.SHARED_DAEMON):
        log, table, clock, _entry = _world(lifetime=lifetime, owner_alive=False)
        assert _reap(log, table, clock) == [], lifetime
        assert _reap(log, table, clock, max_age_s=60.0) == []  # not old yet
        old = clock.wall() + 3600
        (out,) = R.reap(
            log, table, clock, R.Policy(max_age_s=60.0), L.entries(log.events).values(), now=old
        )
        assert out.result == R.TERMINATED, lifetime


def test_a_live_owner_protects_a_durable_process_even_when_old():
    log, table, clock, _ = _world(lifetime=M.DURABLE, owner_alive=True)
    assert (
        R.reap(
            log,
            table,
            clock,
            R.Policy(max_age_s=1.0),
            L.entries(log.events).values(),
            now=clock.wall() + 9999,
        )
        == []
    )


def test_each_pass_is_bounded():
    table = FakeProcControl([ProcState(p, str(p), (f"w{p}",), p, 1) for p in range(500, 510)])
    log, clock = Recorder(), FakeClock(wall=T0 + 5)
    for p in range(500, 510):
        L.record_started(log, table, p, kind="gate", lifetime=M.EPHEMERAL, owner="a", owner_pid=0)
    outs = R.reap(
        log,
        table,
        clock,
        R.Policy(max_per_pass=3, max_age_s=1.0),
        L.entries(log.events).values(),
        now=clock.wall() + 10,
    )
    assert len(outs) == 3 and len(table.signals) == 3


def test_report_lists_without_signalling_and_names_why():
    log, table, clock, _entry = _world(owner_alive=False)
    (a,) = R.report(L.entries(log.events).values(), table, R.Policy(), now=clock.wall())
    assert a.verdict == R.ORPHAN and "owner" in a.reason
    assert table.signals == []


def test_report_of_a_live_owner_is_live():
    log, table, clock, _entry = _world(owner_alive=True)
    (a,) = R.report(L.entries(log.events).values(), table, R.Policy(), now=clock.wall())
    assert a.verdict == R.LIVE


def test_a_lookalike_that_is_not_in_the_ledger_is_only_listed():
    snapshot = [
        ProcInfo(900, 1, "roborev", ("roborev", "daemon", "run"), 1000, "/tmp/pytest-of-x/t1"),
        ProcInfo(901, 1, "vim", ("vim", "x"), 1000, "/home/x"),
        ProcInfo(500, 400, "python", ("python", "gate.py"), 1000, "/w"),
    ]
    log, table, _clock, _entry = _world(owner_alive=False)  # 500 is ledgered
    found = R.lookalikes(snapshot, L.entries(log.events).values(), ["roborev daemon"])
    assert [p.pid for p in found] == [900]
    found_ledgered = R.lookalikes(snapshot, L.entries(log.events).values(), ["gate.py"])
    assert found_ledgered == [], "a ledgered process is managed, not a lookalike"
    assert table.signals == []


def test_the_reaper_module_never_matches_by_command_name():
    import inspect

    src = inspect.getsource(R)
    assert "pkill" not in src and "killall" not in src


# -- the command: `ddflow procs` over a real project log, a fake process table ------------------


def _project(tmp_path, monkeypatch):
    from ddflow.infra.log import EventLog

    monkeypatch.setenv("DDFLOW_AGENT", "t-lane")
    log = EventLog(tmp_path, agent_id="t-lane")
    table = FakeProcControl([OWNER, WORKER])
    L.record_started(
        log,
        table,
        500,
        kind="gate",
        lifetime=M.EPHEMERAL,
        owner="lane-a",
        owner_pid=400,
        group=True,
    )
    table.table.pop(400)  # the owner is gone: the worker is an orphan
    return table


def test_the_command_lists_orphans_and_stops_nothing_without_reap(tmp_path, monkeypatch):
    from ddflow import api

    table = _project(tmp_path, monkeypatch)
    out = api.run_procs(tmp_path, orphans=True, table=table, clock=FakeClock())
    assert out.exit == 0 and out.data["entries"][0]["verdict"] == "orphan"
    assert table.signals == [] and "pid 500" in out.data["text"]


def test_reap_stops_the_orphan_and_records_it(tmp_path, monkeypatch):
    from ddflow import api
    from ddflow.infra.log import EventLog

    table = _project(tmp_path, monkeypatch)
    out = api.run_procs(tmp_path, reap=True, table=table, clock=FakeClock())
    assert out.exit == 0 and out.data["reaped"][0]["result"] == "terminated"
    assert table.inspect(500) is None
    kinds = [
        e.kind
        for e in EventLog(tmp_path, agent_id="t-lane").read_all()
        if e.kind.startswith("proc.")
    ]
    assert kinds == ["proc.started", "proc.reaped"]
    again = api.run_procs(tmp_path, reap=True, table=table, clock=FakeClock())
    assert again.exit == 2, "nothing left to reap is `nothing`, never success"


def test_reap_is_refused_when_the_knob_is_off(tmp_path, monkeypatch):
    from ddflow import api

    table = _project(tmp_path, monkeypatch)
    person_sets(tmp_path, "procs", 'reap = "off"')
    out = api.run_procs(tmp_path, reap=True, table=table, clock=FakeClock())
    assert out.exit == 3 and table.signals == []


def test_the_knobs_default_safe():
    from ddflow.config import Config

    p = Config().procs
    assert (p.reap, p.grace_s, p.max_per_pass, p.max_age_s) == ("request", 5, 20, 0)
    assert p.lookalike == ["roborev daemon"]


def test_the_command_records_a_descendant_and_refuses_a_stranger(tmp_path, monkeypatch):
    from ddflow import api

    monkeypatch.setenv("DDFLOW_AGENT", "t-lane")
    me = ProcState(4242, "1", ("ddflow", "procs"), 4242, 4000)
    table = FakeProcControl(
        [me, ProcState(4000, "2", ("bash",), 4000, 1), ProcState(600, "3", ("job",), 600, 4000),
         ProcState(700, "5", ("other",), 700, 1)]
    )  # fmt: skip
    got = api.run_procs(
        tmp_path,
        record=600,
        kind="job",
        lifetime="ephemeral",
        owner="a",
        table=table,
        clock=FakeClock(),
    )
    assert got.exit == 0 and got.data["recorded"]["pid"] == 600
    bad = api.run_procs(
        tmp_path,
        record=700,
        kind="job",
        lifetime="ephemeral",
        owner="a",
        table=table,
        clock=FakeClock(),
    )
    assert bad.exit == 1 and "descendant" in bad.reason
    assert table.signals == []


def test_a_secret_in_the_command_line_is_redacted_in_the_log_but_the_process_is_still_matched(
    tmp_path,
):
    from ddflow.infra.log import EventLog

    secret = "sk-abcdefghijklmnop1234567890"
    worker = ProcState(500, "9000", ("python", "gate.py", f"--token={secret}", "x" * 900), 500, 400)
    table = FakeProcControl([worker])
    log = EventLog(tmp_path, agent_id="t-lane")
    L.record_started(log, table, 500, kind="gate", lifetime=M.EPHEMERAL, owner="a", owner_pid=400)
    on_disk = "".join(p.read_text() for p in (tmp_path / ".ddflow" / "events").glob("*.jsonl"))
    assert secret not in on_disk, "the command line is free text: redacted at the log's choke point"
    entries = L.entries(log.read_all()).values()
    (a,) = R.report(entries, table, R.Policy(max_age_s=1.0), now=10**10)
    assert a.verdict in (R.ORPHAN, R.KEPT) and a.verdict != R.MISMATCH, (
        "matched by digest, not text"
    )
    (out,) = R.reap(log, table, FakeClock(), R.Policy(max_age_s=1.0), entries, now=10**10)
    assert out.result == R.TERMINATED
