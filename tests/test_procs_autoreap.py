"""The automatic reap pass (PC-reap-pass): opt-in, ledger-only, bounded, recorded, notifying.

Everything runs on `FakeProcControl` and a fake clock: no real process is signalled or looked at.
"""

from __future__ import annotations

import signal

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.adapters.fakes.proccontrol import FakeProcControl
from ddflow.adapters.proccontrol import ProcState
from ddflow.config import Config
from ddflow.core import clock as CK
from ddflow.core.events import Event
from ddflow.services.procs import autoreap as AR
from ddflow.services.procs import ledger as L

T0 = CK.epoch("2026-12-21T10:00:00Z")
OWNER = ProcState(400, "8000", ("ddflow", "lane"), 400, 1)


class Recorder:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def append(self, kind, subject, data=None, **_):
        ev = Event(kind, subject, dict(data or {}), ts=f"2026-12-21T10:00:{len(self.events):02d}Z")
        self.events.append(ev)
        return ev

    def read_all(self):
        return list(self.events)


def _worker(n: int) -> ProcState:
    return ProcState(500 + n, str(9000 + n), ("python", f"gate{n}.py"), 500 + n, 400)


def _world(count=1, *, owner_alive=False):
    workers = [_worker(n) for n in range(count)]
    table = FakeProcControl([OWNER, *workers])
    log = Recorder()
    for w in workers:
        L.record_started(
            log,
            table,
            w.pid,
            kind="gate",
            lifetime="ephemeral",
            owner="lane-a",
            owner_pid=400,
            group=True,
        )
    if not owner_alive:
        table.table.pop(400)
    return log, table, FakeClock(wall=T0 + 5)


def _cfg(reap: str, **procs) -> Config:
    cfg = Config()
    cfg.procs.reap = reap
    cfg.procs.grace_s = 0
    for k, v in procs.items():
        setattr(cfg.procs, k, v)
    return cfg


def _run(log, table, clock, cfg):
    told: list[str] = []
    return AR.run_pass(log, cfg, table, clock, told.append), told


def test_by_default_nothing_is_stopped_and_the_ledger_is_not_even_read():
    log, table, clock = _world()
    for mode in ("request", "off"):
        res, told = _run(log, table, clock, _cfg(mode))
        assert res.ran is False and res.outcomes == [] and told == []
    assert table.signals == []


def test_when_opted_in_a_ledgered_orphan_is_stopped_recorded_and_told():
    log, table, clock = _world()
    res, told = _run(log, table, clock, _cfg("auto"))
    assert res.ran and [o.result for o in res.outcomes] == ["terminated"]
    assert table.signals == [(500, signal.SIGTERM, True)]
    assert log.events[-1].kind == "proc.reaped"
    assert len(told) == 1 and "gate0.py" in told[0] and "terminated" in told[0]


def test_a_live_owners_process_is_never_stopped():
    log, table, clock = _world(owner_alive=True)
    res, told = _run(log, table, clock, _cfg("auto"))
    assert res.outcomes == [] and table.signals == [] and told == []


def test_a_process_the_ledger_never_recorded_is_never_stopped():
    log, table, clock = _world()
    table.table[900] = ProcState(900, "1", ("roborev", "daemon"), 900, 1)
    _run(log, table, clock, _cfg("auto"))
    assert 900 in table.table and all(s[0] != 900 for s in table.signals)


def test_a_pass_stops_at_most_max_per_pass_and_leaves_the_rest_for_the_next():
    log, table, clock = _world(count=5)
    res, _ = _run(log, table, clock, _cfg("auto", max_per_pass=2))
    assert len([o for o in res.outcomes if o.result == "terminated"]) == 2
    assert len(table.signals) == 2
    again, _ = _run(log, table, clock, _cfg("auto", max_per_pass=2))
    assert len(again.outcomes) == 2 and len(table.signals) == 4


def test_a_recycled_pid_is_closed_without_a_signal():
    log, table, clock = _world()
    table.table[500] = ProcState(500, "7777", ("python", "other.py"), 500, 1)
    res, _ = _run(log, table, clock, _cfg("auto"))
    assert [o.result for o in res.outcomes] == ["recycled"]
    assert table.signals == []


def test_a_pass_with_nothing_to_do_says_nothing():
    log, table, clock = _world(count=0)
    res, told = _run(log, table, clock, _cfg("auto"))
    assert res.ran and res.outcomes == [] and told == []


def test_cleanup_apply_runs_the_pass_only_when_opted_in_and_reports_it(tmp_path, monkeypatch):
    from ddflow.api import cleanup_procs as CP

    log, table, clock = _world()
    sent = []
    monkeypatch.setattr(CP.IB, "send", lambda repo, to, text, **kw: sent.append((to, text)))
    off = CP.reap_pass(tmp_path, _cfg("request"), log, agent="impl", table=table, clock=clock)
    assert off == [] and table.signals == [] and sent == []
    on = CP.reap_pass(tmp_path, _cfg("auto"), log, agent="impl", table=table, clock=clock)
    assert on and "reaped 1 orphaned" in on[0] and table.signals == [(500, signal.SIGTERM, True)]
    assert sent and sent[0][0] == "impl" and "terminated" in sent[0][1]
