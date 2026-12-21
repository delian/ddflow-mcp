"""AD-unattended-resumer: an unattended resumer relaunches stopped lanes inside the lane cap.

A fake lane registry (facts, a compare-and-swap adopt on the owner epoch), a fake launcher, a fake
decision ledger and the FakeClock stand for the ports. The pure plan and the thin actor are judged
without a repository, a process or a clock of their own."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import replace

import pytest

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.config import Config
from ddflow.services.autodrive import act as ACT
from ddflow.services.autodrive import resume as RS

NOW = 1_700_000_000.0


def cand(lane="lane-a", item="T-a", cls="DEAD_OWNER_ORPHAN", epoch=1, **kw):
    base = {"lane": lane, "item": item, "cls": cls, "epoch": epoch, "decided": True, "own": True}
    return RS.Candidate(**{**base, **kw})


def world(**kw):
    return RS.World(**{**{"now": NOW, "live": 0}, **kw})


def policy(mode="auto", **kw):
    return RS.Policy(**{**{"mode": mode}, **kw})


def by_lane(verdicts):
    return {v.lane: v for v in verdicts}


# --- the pure plan ----------------------------------------------------------------------


def test_a_stopped_lane_with_unfinished_work_is_resumed_in_auto():
    got = RS.plan([cand()], world(), policy())
    assert [(v.lane, v.action) for v in got] == [("lane-a", RS.RESUME)]


@pytest.mark.parametrize("mode", ["off", "advise"])
def test_off_and_advise_never_resume(mode):
    got = RS.plan([cand()], world(), policy(mode))
    assert all(v.action != RS.RESUME for v in got)
    assert [v.action for v in got] == ([] if mode == "off" else [RS.ADVISE])


def test_the_lane_cap_counts_live_lanes_and_this_pass():
    cs = [cand(f"l{i}", f"T{i}", epoch=i) for i in range(4)]
    got = RS.plan(cs, world(live=3), policy(lane_cap=5, per_tick=9))
    acts = [v.action for v in got]
    assert acts == [RS.RESUME, RS.RESUME, RS.SKIP, RS.SKIP]
    assert "lane cap" in got[2].reason


def test_per_tick_bounds_one_pass():
    cs = [cand(f"l{i}", f"T{i}") for i in range(4)]
    got = RS.plan(cs, world(), policy(lane_cap=9, per_tick=1))
    assert [v.action for v in got].count(RS.RESUME) == 1


def test_a_paused_dispatch_resumes_nothing():
    got = RS.plan([cand()], world(paused=True), policy())
    assert got[0].action == RS.SKIP and "paused" in got[0].reason


def test_a_paused_lane_is_never_resumed():
    got = by_lane(
        RS.plan([cand("p"), cand("q", "T-q")], world(paused_lanes=frozenset({"p"})), policy())
    )
    assert got["p"].action == RS.SKIP and got["q"].action == RS.RESUME


def test_an_item_waiting_on_an_approval_is_not_resumed():
    got = RS.plan([cand()], world(approvals=frozenset({"T-a"})), policy())
    assert got[0].action == RS.SKIP and "approval" in got[0].reason


def test_an_item_waiting_on_a_held_glob_is_not_resumed():
    got = RS.plan([cand()], world(held={"T-a": "ddflow/x.py"}), policy())
    assert got[0].action == RS.SKIP and "ddflow wait" in got[0].reason


def test_a_peer_live_lane_and_a_peer_controllers_lane_are_never_taken():
    got = by_lane(
        RS.plan([cand("peer", cls="PEER_LIVE"), cand("other", "T-o", own=False)], world(), policy())
    )
    assert got["peer"].action == RS.SKIP and got["other"].action == RS.SKIP


@pytest.mark.parametrize("cls", ["DIRTY_TREE", "FINISHED_UNMERGED"])
def test_work_that_needs_a_persons_judgment_is_not_resumed(cls):
    assert RS.plan([cand(cls=cls)], world(), policy())[0].action == RS.SKIP


def test_an_owner_that_cannot_be_checked_is_not_resumed():
    assert RS.plan([cand(decided=False)], world(), policy())[0].action == RS.SKIP


def test_backoff_doubles_and_the_retry_budget_ends_it():
    p = policy(retries=3, backoff_s=60, window_s=3600)
    t = lambda *a: {"lane-a": tuple(NOW - x for x in a)}  # noqa: E731
    assert RS.plan([cand()], world(attempts=t(30)), p)[0].action == RS.SKIP  # 30s < 60s
    assert RS.plan([cand()], world(attempts=t(90)), p)[0].action == RS.RESUME
    assert RS.plan([cand()], world(attempts=t(90, 200)), p)[0].action == RS.SKIP  # 90s < 120s
    spent = RS.plan([cand()], world(attempts=t(900, 1000, 2000)), p)[0]
    assert spent.action == RS.SKIP and "budget" in spent.reason
    old = t(9000, 9500, 9900)  # outside the window: forgotten
    assert RS.plan([cand()], world(attempts=old), p)[0].action == RS.RESUME


def test_the_plan_is_pure_and_deterministic():
    cs = [cand("b", "T-b"), cand("a", "T-a")]
    assert RS.plan(cs, world(), policy()) == RS.plan(cs, world(), policy())


def test_policy_reads_the_config_section():
    cfg = Config()
    assert cfg.autodrive.resume == "advise"
    assert cfg.autodrive.lane_cap == 5
    assert RS.Policy.of(cfg) == RS.Policy(
        mode="advise",
        lane_cap=5,
        per_tick=cfg.autodrive.per_tick,
        retries=cfg.autodrive.retries,
        backoff_s=cfg.autodrive.backoff_s,
        window_s=cfg.autodrive.window_s,
    )
    assert replace(RS.Policy.of(cfg), mode="auto").mode == "auto"


# --- the actor over fake ports -----------------------------------------------------------


class FakeRegistry:
    """Lane facts plus a compare-and-swap adopt on the owner epoch, shared by two controllers."""

    def __init__(self, cands, w=None):
        self.cands, self.w = list(cands), w or world()
        self.epochs = {c.lane: c.epoch for c in self.cands}
        self.adopted: list[tuple[str, int]] = []

    def facts(self):
        return [replace(c, epoch=self.epochs[c.lane]) for c in self.cands], self.w

    def exclusive(self):
        return self.lock

    lock = contextlib.nullcontext(True)

    def paused(self):
        return self.w.paused

    def live(self):
        return self.w.live + self.extra_live

    extra_live = 0

    def adopt(self, lane, epoch):
        if self.epochs[lane] != epoch:
            return False, "the lane moved since it was read"
        self.epochs[lane] += 1
        self.adopted.append((lane, epoch))
        return True, ""


class FakeLauncher:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def launch(self, lane, item):
        self.calls.append((lane, item))
        return self.ok, "" if self.ok else "supervisor refused"


class FakeLedger:
    def __init__(self):
        self.rows: list[dict] = []

    def attempts(self):
        return {}

    def record(self, row):
        self.rows.append(row)


def run(reg, launcher, ledger, mode="auto", **kw):
    return ACT.run(reg, launcher, ledger, FakeClock(NOW), policy(mode, **kw))


def test_a_stopped_lane_is_adopted_launched_once_and_recorded():
    reg, la, led = FakeRegistry([cand()]), FakeLauncher(), FakeLedger()
    run(reg, la, led)
    assert reg.adopted == [("lane-a", 1)] and la.calls == [("lane-a", "T-a")]
    [row] = [r for r in led.rows if r["outcome"] == "started"]
    assert row["lane"] == "lane-a" and row["epoch"] == 1 and row["actor"] == "autodrive"


def test_the_same_identity_is_used_the_lane_is_never_renamed():
    reg, la, led = FakeRegistry([cand("impl-x", "T-x")]), FakeLauncher(), FakeLedger()
    run(reg, la, led)
    assert la.calls == [("impl-x", "T-x")] and reg.adopted[0][0] == "impl-x"


def test_a_second_controller_does_not_double_resume():
    reg, la1, la2, led = FakeRegistry([cand()]), FakeLauncher(), FakeLauncher(), FakeLedger()
    stale = reg.facts()  # both controllers read the same epoch before either acts
    run(reg, la1, led)

    class Stale(FakeRegistry):
        def facts(self):
            return stale

    second = Stale([cand()])
    second.epochs = reg.epochs  # the shared owner log
    ACT.run(second, la2, led, FakeClock(NOW), policy())
    assert la1.calls == [("lane-a", "T-a")] and la2.calls == []
    assert any(r["outcome"] == "skipped" for r in led.rows)


@pytest.mark.parametrize("mode", ["off", "advise"])
def test_off_and_advise_write_nothing_and_start_nothing(mode):
    reg, la, led = FakeRegistry([cand()]), FakeLauncher(), FakeLedger()
    got = run(reg, la, led, mode)
    assert reg.adopted == [] and la.calls == [] and led.rows == []
    assert (not got) if mode == "off" else got[0].action == RS.ADVISE


def test_a_failed_launch_is_recorded_as_an_attempt_and_not_retried_in_the_pass():
    reg, la, led = FakeRegistry([cand()]), FakeLauncher(ok=False), FakeLedger()
    run(reg, la, led)
    assert la.calls == [("lane-a", "T-a")]
    assert [r["outcome"] for r in led.rows] == ["failed"] and led.rows[0]["attempt"] == 1


def test_a_blocked_lane_is_recorded_once_as_skipped_with_the_reason():
    reg, la, led = (
        FakeRegistry([cand()], world(approvals=frozenset({"T-a"}))),
        FakeLauncher(),
        FakeLedger(),
    )
    run(reg, la, led)
    assert reg.adopted == [] and la.calls == []
    assert [r["outcome"] for r in led.rows] == ["skipped"] and "approval" in led.rows[0]["reason"]


def test_the_actor_never_kills_anything():
    assert not any(n in dir(ACT) for n in ("kill", "terminate", "signal"))


def test_two_controllers_never_overrun_the_cap_together():
    """Two controllers start together over one owner log: the exclusive section makes the cap check
    and the spend one step, and the per-lane adopt stays a compare-and-swap on the shared epochs."""
    mutex, start = threading.Lock(), threading.Barrier(2)
    epochs = {"a": 1, "b": 1}
    live = [0]

    class Controller:
        def exclusive(self):
            return _Held()

        def facts(self):
            return [cand(l, f"T-{l}", epoch=epochs[l]) for l in ("a", "b")], world(live=live[0])  # noqa: E741

        def paused(self):
            return False

        def live(self):
            return live[0]

        def adopt(self, lane, epoch):
            if epochs[lane] != epoch:
                return False, "moved"
            epochs[lane] += 1
            return True, ""

    class _Held:
        def __enter__(self):
            mutex.acquire()
            return True

        def __exit__(self, *a):
            mutex.release()

    calls: list[str] = []

    class L:
        def launch(self, lane, item):
            live[0] += 1
            calls.append(lane)
            return True, ""

    def controller():
        start.wait()
        run(Controller(), L(), FakeLedger(), lane_cap=1, per_tick=1)

    ts = [threading.Thread(target=controller) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1


def test_only_a_started_or_failed_launch_is_an_attempt():
    reg, la, led = FakeRegistry([cand()], world(paused=True)), FakeLauncher(), FakeLedger()
    run(reg, la, led)
    assert led.rows[0]["outcome"] == "skipped" and led.rows[0]["attempt"] == 0


def test_a_lock_not_obtained_does_nothing():
    class Busy(FakeRegistry):
        def exclusive(self):
            return contextlib.nullcontext(False)

    reg, la, led = Busy([cand()]), FakeLauncher(), FakeLedger()
    assert run(reg, la, led) == [] and la.calls == [] and led.rows == []


def test_the_cap_is_rechecked_just_before_each_adopt():
    """Another controller started a lane after the facts were read: nothing is adopted over the cap."""

    class Racing(FakeRegistry):
        def live(self):
            return 5  # a peer filled the cap since facts()

    reg, la, led = Racing([cand()], world(live=0)), FakeLauncher(), FakeLedger()
    run(reg, la, led, lane_cap=5)
    assert reg.adopted == [] and la.calls == []
    assert "since the plan was read" in led.rows[0]["reason"]


def test_the_default_adapter_ticks_without_acting_in_advise_and_off(tmp_path):
    from ddflow.api import autodrive_resume as AR
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    log = EventLog(tmp_path, "ctl")
    st = fold(log.read_all(), strict=False)
    for mode in ("off", "advise"):
        cfg = Config()
        cfg.autodrive.resume = mode
        assert AR.tick(tmp_path, log, cfg, st, None) == []
    assert not [e for e in log.read_all() if e.kind == "lane.resume"]


def test_the_exclusive_lock_is_refused_while_held(tmp_path):
    from ddflow.api import autodrive_resume as AR
    from ddflow.infra.log import EventLog

    cfg = Config()
    cfg.dispatch.launch_lock_wait_s = 0
    reg = AR._Registry(tmp_path, EventLog(tmp_path, "ctl"), cfg, None, None)
    with reg.exclusive() as outer:
        assert outer is True
        with reg.exclusive() as inner:
            assert inner is False


def test_the_recorded_class_is_the_candidates_not_the_actors():
    reg, la, led = FakeRegistry([cand(cls="RESTARTED_BOOT")]), FakeLauncher(), FakeLedger()
    run(reg, la, led)
    assert led.rows[0]["class"] == "RESTARTED_BOOT" and led.rows[0]["actor"] == "autodrive"


def test_a_pause_recorded_after_the_plan_stops_the_adopt():
    class PausesLater(FakeRegistry):
        def paused(self):
            return True  # recorded between facts() and the adopt

    reg, la, led = PausesLater([cand()]), FakeLauncher(), FakeLedger()
    run(reg, la, led)
    assert reg.adopted == [] and la.calls == [] and "paused" in led.rows[0]["reason"]


def test_a_lane_adopted_and_failed_to_launch_stays_a_candidate(repo):
    from ddflow.api import autodrive_resume as AR
    from ddflow.core.model import fold
    from ddflow.infra import procowner as PO
    from ddflow.infra.log import EventLog
    from ddflow.services.lanes import owner as OW

    cfg, log = Config(), EventLog(repo, "ctl")
    log.append("task.added", "T-x", {"title": "x", "globs": ["x.py"]})
    me = PO.Instance("s1", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 1, "1")
    OW.record_claim(log, cfg, "lane-x", me)
    log.append(
        "lane.resume",
        "s",
        {"lane": "lane-x", "item": "T-x", "class": "RESTARTED_BOOT", "epoch": 1, "outcome": "failed",
         "actor": "autodrive", "attempt": 1, "reason": "", "mode": "auto", "session": ""},
    )  # fmt: skip
    st, events = fold(log.read_all(), strict=False), log.read_all()
    reg = AR._Registry(repo, log, cfg, st, None)
    got = reg._failed_launches(events, OW.latest(events), set())
    assert [(c.lane, c.item, c.cls) for c in got] == [("lane-x", "T-x", "RESTARTED_BOOT")]
    assert reg._failed_launches(events, OW.latest(events), {"lane-x"}) == []


def test_a_failed_launch_is_not_retried_once_the_lane_shows_life(repo):
    import time

    from ddflow.api import autodrive_resume as AR
    from ddflow.core.model import fold
    from ddflow.infra import procowner as PO
    from ddflow.infra.log import EventLog
    from ddflow.services.lanes import owner as OW

    cfg, log = Config(), EventLog(repo, "ctl")
    log.append("task.added", "T-y", {"title": "y", "globs": ["y.py"]})
    me = PO.Instance("s1", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 1, "1")
    OW.record_claim(log, cfg, "lane-y", me)
    log.append(
        "lane.resume",
        "s",
        {"lane": "lane-y", "item": "T-y", "class": "RESTARTED_BOOT", "epoch": 1, "outcome": "failed",
         "actor": "autodrive", "attempt": 1, "reason": "", "mode": "auto", "session": ""},
    )  # fmt: skip
    time.sleep(0.01)
    log.append(
        "lease.acquired",
        "T-y",
        {"holder": "lane-y", "at": time.time(), "ttl_s": 5400, "kind": "task"},
    )
    events = log.read_all()
    reg = AR._Registry(repo, log, cfg, fold(events, strict=False), None)
    assert reg._failed_launches(events, OW.latest(events), set()) == []


def test_an_owner_without_controller_metadata_is_not_ours(repo):
    from ddflow.api import autodrive_resume as AR
    from ddflow.infra import procowner as PO
    from ddflow.infra.log import EventLog
    from ddflow.services.lanes import owner as OW

    cfg, log = Config(), EventLog(repo, "ctl")
    cfg.controllers.record = False
    me = PO.Instance("s1", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 1, "1")
    OW.record_claim(log, cfg, "lane-z", me)
    events = log.read_all()
    reg = AR._Registry(repo, log, cfg, None, None)
    assert reg._own(OW.latest(events), "lane-z") is False
    assert reg._own(OW.latest(events), "no-owner") is True
