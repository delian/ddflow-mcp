"""Bcad31cca5f: what the digest and the forecast read from a long log is read once and only where needed."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lanes_fixture import T0, Log, build_inputs
from metrics_fixture import NOW, H, frozen, twelve

from ddflow.services.lanes import ledger as LG
from ddflow.services.metrics import facts as F
from ddflow.services.metrics import forecast as FC
from ddflow.services.metrics import service as SVC


class _Counted(dict):
    """The items of a state, counting how often all of them are gone through."""

    scans = 0

    def values(self):
        type(self).scans += 1
        return super().values()


def _scans(lanes: int) -> int:
    log = Log()
    for n in range(lanes):
        log.task(f"T{n}", f"f{n}.py")
        log.claim(f"lane{n}", f"T{n}", T0 + n, f"f{n}.py")
    st, cfg, plan = build_inputs(log.events, T0 + 60)
    st.items = _Counted(st.items)
    _Counted.scans = 0
    found = LG.build(log.events, st, cfg, T0 + 60, plan)
    assert sorted(ln.item for ln in found) == sorted(f"T{n}" for n in range(lanes))
    return _Counted.scans


def test_the_items_are_not_gone_through_again_for_every_lane():
    assert _scans(40) == _scans(4)


@pytest.mark.parametrize("newest", ["A", "B"])
def test_a_lane_with_two_leases_shows_the_one_with_the_newest_heartbeat(newest):
    log = Log()
    for tid in ("A", "B"):
        log.task(tid, f"{tid}.py")
        log.claim("lane", tid, T0, f"{tid}.py")
    log.beat("lane", newest, T0 + 30)
    st, cfg, plan = build_inputs(log.events, T0 + 60)
    assert [ln.item for ln in LG.build(log.events, st, cfg, T0 + 60, plan)] == [newest]


def _chain() -> Log:
    log = twelve()
    for tid, needs in (("A", ""), ("B", "A")):
        log.task(tid, f"{tid}.py", needs)
    log.claim("a9", "A", NOW - H, "A.py")
    for n in range(20):
        log.beat("a9", "A", NOW - H + n)
    return log


def test_the_facts_of_a_forecast_give_the_same_forecast_as_all_the_facts():
    log = _chain()
    st, cfg, now = frozen(log)
    every, few = F.collect(log.events, st, now, cfg), F.collect_spans(log.events, st, now, cfg)
    assert FC.forecast(few, st, cfg, now) == FC.forecast(every, st, cfg, now)
    assert few.spans["A"] == every.spans["A"] and few.waits == every.waits


@pytest.mark.parametrize("view", ["forecast"])
def test_a_forecast_reads_the_time_of_no_event_it_does_not_use(monkeypatch, view):
    log = _chain()
    st, cfg, now = frozen(log)
    read = []
    real = F.PR.epoch
    monkeypatch.setattr(F.PR, "epoch", lambda ts: read.append(ts) or real(ts))
    answer = SVC.run(log.events, st, cfg, now, view=view)
    used = [e for e in log.events if e.kind in F.SPAN_KINDS]
    assert answer.ok and len(read) == len(used) < len(log.events)
