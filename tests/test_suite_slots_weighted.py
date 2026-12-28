"""Test workers come from one host-wide pool (DX-suite-slots-weighted-by-workers): a suite counts by
its workers, not as one run. A fake state directory and fake cores; no test process is started."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import pytest

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.fakes.host_resources import FakeHostResources
from ddflow.adapters.host_resources import Resources
from ddflow.config import Config
from ddflow.infra.signals import FakeSource
from ddflow.services import suitelock as SL
from ddflow.services import suitetickets as TK
from ddflow.services import workerpool as WP
from ddflow.services import workers as WK

ROOT = Path(__file__).resolve().parents[1]
CORES = 192


@pytest.fixture(autouse=True)
def _no_quota(monkeypatch):
    """The quota of the machine that runs these tests is no part of them."""
    monkeypatch.setattr(WK, "HostProbe", lambda: FakeHostResources(Resources(cpu_cores=None)))


class _Ticks:
    """A clock that moves only when somebody sleeps: a wait is counted, not timed."""

    def __init__(self) -> None:
        self.now, self.naps, self.on_nap = 100.0, 0, {}

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.naps += 1
        self.on_nap.get(self.naps, lambda: None)()

    def __getattr__(self, name):  # wall time stays the machine's
        return getattr(CLOCK, name)


@pytest.fixture
def ticks(monkeypatch) -> _Ticks:
    clock = _Ticks()
    monkeypatch.setattr(WP, "CLOCK", clock)
    monkeypatch.setattr(SL, "CLOCK", clock)
    monkeypatch.setattr(SL, "time", clock)
    return clock


def _cfg(*, high=0.75, top=96, wait=0.0, slots=9) -> Config:
    cfg = Config()
    cfg.ci.max_workers = top
    cfg.ci.suite_wait_s = wait
    cfg.suites.max_concurrent = slots
    cfg.suites.load_ceiling_per_core = 1e9
    cfg.schedule.signals["load_per_core"] = {"low": 0.1, "high": high}
    return cfg


def _draw(cfg, base, want, who="a", least=None, **kw):
    """One run's draw, as another process would make it (each in a context of its own)."""
    return WP.draw(cfg, want, who, base, cores=CORES, least=least, say=lambda _t: None, **kw)


def _in_use(base) -> int:
    return sum(h.units for h in WP._held(Path(base) / WP.DIR))


def _waiting(base) -> int:
    return len(TK.live(Path(base) / WP.DIR / "queue", 120.0, 0.0))


def _others(stack: ExitStack, cfg, base, *wants):
    """Runs that hold their workers already; their threads keep them apart from this one."""
    got = []
    for i, want in enumerate(wants):
        ready, done = threading.Event(), threading.Event()

        def run(want=want, who=f"other-{i}", ready=ready, done=done):
            with _draw(cfg, base, want, who) as grant:
                got.append(grant.n)
                ready.set()
                done.wait(30)

        t = threading.Thread(target=run)
        t.start()
        stack.callback(t.join)
        stack.callback(done.set)
        assert ready.wait(10)
    return got


def test_the_budget_is_the_share_of_the_cores_that_the_worker_count_aims_at():
    assert WK.budget(_cfg(), CORES) == 144
    assert WK.budget(_cfg(high=0.5), 8) == 4
    assert WK.budget(_cfg(high=0.1), 1) == 1


def test_the_budget_is_never_above_the_cpu_quota_of_the_host(tmp_path, monkeypatch):
    """A container with two cores of a big machine: its runs share two, not two each."""
    monkeypatch.setattr(WK, "HostProbe", lambda: FakeHostResources(Resources(cpu_cores=2.0)))
    cfg = _cfg()
    assert WK.budget(cfg, CORES) == 2
    with ExitStack() as stack:
        assert _others(stack, cfg, tmp_path, 96) == [2]
        with pytest.raises(WP.PoolBusy), _draw(cfg, tmp_path, 96):
            raise AssertionError("two runs of two workers on two cores")


def test_one_run_alone_gets_what_it_asks_for_and_several_share(tmp_path):
    cfg = _cfg()
    with ExitStack() as stack:
        got = _others(stack, cfg, tmp_path, 96, 96, 96, 96)
        assert got == [96, 24, 12, 8]  # half of what is free, never under the floor of 8
        assert _in_use(tmp_path) == sum(got) <= WK.budget(cfg, CORES)
    assert _in_use(tmp_path) == 0


def test_a_run_that_finds_no_room_for_its_floor_waits_and_says_who_holds_the_workers(tmp_path):
    cfg = _cfg(top=200)
    with ExitStack() as stack:
        assert _others(stack, cfg, tmp_path, 200) == [144]  # wider than the budget: clamped
        with pytest.raises(WP.PoolBusy) as busy, _draw(cfg, tmp_path, 96):
            raise AssertionError("it ran beside a full pool")
    assert "144 of 144" in str(busy.value) and "other-0" in str(busy.value)


def test_a_suite_waits_for_half_of_what_it_wants_and_takes_less_when_its_wait_is_over(
    tmp_path, ticks
):
    cfg = _cfg()
    with ExitStack() as stack:
        _others(stack, cfg, tmp_path, 96, 48)  # 96 + 24: 24 of 144 are free
        with _draw(cfg, tmp_path, 96, least=48, wait_s=3 * WP.POLL_S) as grant:
            assert (grant.n, ticks.naps) == (24, 3)
            assert grant.waited_s == pytest.approx(3 * WP.POLL_S)
        with _draw(cfg, tmp_path, 96, wait_s=3 * WP.POLL_S) as grant:  # no more than its floor
            assert (grant.n, ticks.naps) == (12, 3)


def test_a_heavy_head_is_not_starved_by_light_arrivals(tmp_path):
    cfg = _cfg(wait=20)
    order: list[str] = []
    with ExitStack() as stack:
        hold = threading.Event()

        def first():
            with _draw(cfg, tmp_path, 120, "first"):
                hold.wait(30)

        def later(who, want, least=None):
            with _draw(cfg, tmp_path, want, who, least=least, wait_s=20):
                order.append(who)

        lead = threading.Thread(target=first)
        lead.start()
        stack.callback(lead.join)
        stack.callback(hold.set)
        _until(lambda: _in_use(tmp_path) == 120)
        heavy = threading.Thread(target=later, args=("heavy", 96, 48))
        heavy.start()
        _until(lambda: _waiting(tmp_path) == 1)
        light = threading.Thread(target=later, args=("light", 4))  # 24 are free: it would fit
        light.start()
        _until(lambda: _waiting(tmp_path) == 2)
        time.sleep(0.6)
        assert order == []
        hold.set()
        heavy.join(20)
        light.join(20)
    assert order[0] == "heavy" and sorted(order) == ["heavy", "light"]


def _until(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def test_the_workers_of_a_killed_run_come_back(tmp_path):
    code = textwrap.dedent(
        f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from ddflow.config import Config
        from ddflow.services import workerpool as WP
        WP.WK.budget = lambda *_a: 144
        cfg = Config(); cfg.ci.max_workers = 96
        with WP.draw(cfg, 96, "doomed", {str(tmp_path)!r}, cores={CORES}, say=print):
            print("held", flush=True); time.sleep(60)
        """
    )
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        assert _in_use(tmp_path) == 96
    finally:
        p.kill()
        p.wait()
    assert _in_use(tmp_path) == 0
    with _draw(_cfg(), tmp_path, 96) as grant:
        assert grant.n == 96


def test_a_run_inside_a_run_never_waits_and_is_counted_beside_it(tmp_path):
    """Both may run tests at once, so one allowance for the two would hide half of the workers."""
    cfg = _cfg()
    with _draw(cfg, tmp_path, 96, "outer") as outer, _draw(cfg, tmp_path, 96, "inner") as inner:
        assert (outer.n, inner.n, inner.nested) == (96, 24, True)
        assert _in_use(tmp_path) == 120
        assert _count(cfg).n == 24
    assert _in_use(tmp_path) == 0


def test_a_run_inside_a_run_gets_its_floor_from_a_full_pool(tmp_path, ticks):
    """The outer run may wait for the inner one, so the inner one must not wait for workers."""
    cfg = _cfg(top=200, wait=60)
    with _draw(cfg, tmp_path, 144, "outer"), _draw(cfg, tmp_path, 150, "inner") as inner:
        assert (inner.n, _in_use(tmp_path), ticks.naps) == (8, 152, 0)


CHILD = f"""
import sys, time
sys.path.insert(0, {str(ROOT)!r})
from ddflow.config import Config
from ddflow.services import workerpool as WP
WP.WK.budget = lambda *_a: 144
cfg = Config(); cfg.ci.max_workers = 96
with WP.draw(cfg, 96, "child", sys.argv[1], cores={CORES}, wait_s=0, say=print) as g:
    print(g.n, g.nested, flush=True)
    sys.stdin.read()
"""


def test_a_run_of_a_child_process_is_inside_too_and_stays_counted_when_it_outlives_the_outer(
    tmp_path,
):
    with _draw(_cfg(), tmp_path, 96, "outer"):
        p = subprocess.Popen(
            ["sh", "-c", '"$0" -c "$1" "$2"; true', sys.executable, CHILD, str(tmp_path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        try:
            assert p.stdout.readline().split() == ["24", "True"]
            assert _in_use(tmp_path) == 120
        except BaseException:
            p.kill()
            raise
    try:
        assert _in_use(tmp_path) == 24
    finally:
        p.communicate(timeout=30)
    assert _in_use(tmp_path) == 0


# -- the whole suites ---------------------------------------------------------


def _suite(cfg, base, who, load=0.0, **kw):
    return SL.hold(cfg, who, base, source=FakeSource([{"load": load}] * 99), cores=CORES,
                   say=lambda _t: None, **kw)  # fmt: skip


def _count(cfg, **kw):
    return WK.compute(cfg, source=FakeSource([{"load": 0.0}]), cores=CORES, **kw)


def test_every_suite_draws_and_its_worker_count_stays_within_the_grant(tmp_path):
    cfg = _cfg()
    with ExitStack() as stack:
        _others(stack, cfg, tmp_path, 96)
        with _suite(cfg, tmp_path, "suite"):
            assert _in_use(tmp_path) == 96 + 48
            got = _count(cfg, holding_suite=True)
            assert got.n == 48 and got.inputs["granted"] == 48
            cfg.ci.workers = "96"  # a fixed count is held to the grant as well
            assert _count(cfg, holding_suite=True).n == 48
            cfg.ci.workers = "auto"
            assert _count(cfg, files=3).n == 3
        assert _in_use(tmp_path) == 96
        assert _count(cfg).n == 96  # outside a grant nothing is capped


def test_a_suite_that_gets_no_workers_is_busy_and_gives_its_slot_back(tmp_path):
    cfg = _cfg(top=200, slots=1)
    with ExitStack() as stack:
        _others(stack, cfg, tmp_path, 200)
        with pytest.raises(SL.SuiteBusy) as busy, _suite(cfg, tmp_path, "suite"):
            raise AssertionError("it ran beside a full pool")
        assert "test workers" in str(busy.value)
        assert SL.running(cfg, tmp_path)[0] == []


def test_the_refusal_names_the_holder_of_the_workers_and_the_whole_wait(tmp_path, ticks):
    """Its own slot note is on disk by then: a suite must not be said to block itself."""
    cfg = _cfg(top=200, slots=1, wait=4 * SL.QUEUE_POLL_S)
    with ExitStack() as stack:
        _others(stack, cfg, tmp_path, 200)
        gate = threading.Event()

        def earlier():
            with _slot_only(cfg, tmp_path):
                gate.wait(30)

        first = threading.Thread(target=earlier)
        first.start()
        stack.callback(first.join)
        stack.callback(gate.set)
        _until(lambda: SL._held(tmp_path, 0))
        # It queues three looks for the slot, then one for workers.
        ticks.on_nap[3] = lambda: (gate.set(), first.join())
        with pytest.raises(SL.SuiteBusy) as busy, _suite(cfg, tmp_path, "suite"):
            pass
    assert busy.value.holder["holder"] == "other-0" and busy.value.holder["at_iso"]
    assert "blocked on" in str(busy.value) and "/ suite since" not in str(busy.value)
    assert ticks.naps == 4 and busy.value.waited_s == pytest.approx(4 * SL.QUEUE_POLL_S)


def _slot_only(cfg, base):
    """A suite of an older ddflow: it holds the slot and draws no workers."""
    from ddflow.services import slots

    return slots.Slots(base, SL.NAME).hold(
        1, 10
    )  # a look at the slot takes its lock for an instant


def test_the_wait_for_workers_renews_the_callers_lease(tmp_path):
    cfg = _cfg(top=200, wait=1.0)
    beats = []
    with ExitStack() as stack:
        _others(stack, cfg, tmp_path, 200)
        with (
            pytest.raises(SL.SuiteBusy),
            _suite(cfg, tmp_path, "suite", on_tick=lambda: beats.append(1), tick_s=0.2),
        ):
            pass
    assert beats
