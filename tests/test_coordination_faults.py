"""Coordination faults, end to end: a faulty worker through the lane driver, the lane ledger,
the advisor, the lease and the hook, and the conformance run (XA-coordination-fault-suite).

Each fault is a row of tests/fixtures/lane_driver/faults.jsonl: what the worker does, the
status the driver records, the next call the advisor prints and the CLASS the lane's end will
carry once XA-lane-end-record lands (``end_class``; a row whose class has no record today names
the task or bug that owns the gap in ``defect``). Every fault must end in a recorded outcome
and a next call; none may hang past its bound, leak a process, a home or a slot, or turn
"unavailable" into "passed" (r-bounded-everything, r-unavailable-not-pass). No model, no
network: the workers are scripts and `FakeLane`.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log, build_inputs

from ddflow.adapters import lanes as L
from ddflow.adapters.fakes.lanes import FakeLane
from ddflow.config import Config
from ddflow.core import leasesnap
from ddflow.services import lane_headless as lh
from ddflow.services import lanes as LN
from ddflow.services import leases
from ddflow.services.engines import limit_detect, stream_map
from ddflow.services.lanes import budgetstop as BS
from ddflow.services.lanes import states as S
from ddflow.services.swarm import conformance as CF
from ddflow.services.swarm import lanehooks_check as CK

FIX = Path(__file__).parent / "fixtures" / "lane_driver"
ROWS = [json.loads(line) for line in (FIX / "faults.jsonl").read_text().splitlines() if line]
BY_FAULT = {r["fault"]: r for r in ROWS}
#: Every fault the item names; the table must carry each one, once.
NAMED = (
    "lost-worker",
    "crash-mid-stream",
    "quota-exhaustion",
    "missing-auth-key",
    "invalid-auth",
    "model-unavailable",
    "stream-garbage",
    "partial-write",
    "exit-zero-no-result",
    "silence-past-idle",
    "ignores-cancel",
    "duplicate-launch",
    "double-claim",
    "lease-lapse-while-running",
    "permission-outside-lease",
    "handle-dropped",
)
RULES = stream_map.parse_rules(
    [
        {
            "when": {"path": "type", "equals": "session"},
            "emit": "started",
            "fields": {"session": "sessionId"},
        },
        {
            "when": {"path": "type", "equals": "tool_call"},
            "emit": "tool",
            "fields": {"name": "tool"},
        },
        {"when": {"path": "reason.kind", "equals": "completed"}, "emit": "settled", "fields": {}},
    ]
)
LIMIT = limit_detect.parse({"exit_codes": [75], "messages": ["resets (?P<reset>at \\d+)"]})
EXIT_CODES = {"2": "error", "3": "auth", "4": "model", "75": "limit"}
BOUND_S = 10  #: no fault may take longer than this to reach its recorded outcome

PRELUDE = textwrap.dedent(
    """
    import json, os, signal, sys, time
    def line(o):
        print(json.dumps(o), flush=True)
    started = lambda: line({"type": "session", "sessionId": "s-1"})
    tool = lambda: line({"type": "tool_call", "tool": "Read"})
    """
)
#: What each faulty worker does after its prelude.
SCRIPTS = {
    "kill_self": "started()\nos.kill(os.getpid(), signal.SIGKILL)",
    "crash": "started(); tool(); sys.exit(2)",
    "quota": "started(); sys.exit(75)",
    "quota_message": "started(); sys.stderr.write('limit resets at 17'); sys.exit(1)",
    "auth": "started(); sys.exit(3)",
    "model_gone": "started(); sys.exit(4)",
    "garbage": (
        "started(); print('not json at all'); print('{\"type\": \"noise\"}');"
        " print('[1, 2]'); line({'reason': {'kind': 'completed'}})"
    ),
    "partial_line": (
        "started(); line({'reason': {'kind': 'completed'}});"
        ' sys.stdout.write(\'{"type": "tool_call", "tool": "Re\'); sys.exit(0)'
    ),
    "no_result": "started(); tool(); sys.exit(0)",
    "silent": "started(); time.sleep(120)",
    "deaf": (
        "signal.signal(signal.SIGINT, signal.SIG_IGN); signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "started()\nwhile True: time.sleep(0.05)"
    ),
}


def worker(tmp_path: Path, name: str) -> str:
    path = tmp_path / f"{name}.py"
    path.write_text(PRELUDE + SCRIPTS[name] + "\n")
    return str(path)


def spec(tmp_path: Path, name: str, lane: str = "t", **kw) -> L.LaunchSpec:
    kw = {"stop_grace_s": 0.5, "exit_codes": EXIT_CODES, "limit": LIMIT, **kw}
    return L.LaunchSpec(
        name=lane, argv=(sys.executable, worker(tmp_path, name)), stream_rules=RULES, **kw
    )


def settled(driver, h) -> L.LaneStatus:
    """The status once the worker has ended; the wait is bounded, never open."""
    deadline = time.monotonic() + BOUND_S
    while driver.status(h).state == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    return driver.status(h)


def assert_no_leak(h, home: Path) -> None:
    """After the stop: the process group is gone and the private home is removed."""
    with pytest.raises(ProcessLookupError):
        os.killpg(h.popen.pid, 0)
    assert not home.exists()


@pytest.fixture
def driver():
    return lh.ProcessHeadless()


#: The closed class vocabulary of XA-lane-end-record, plus the classes of faults that end no
#: worker (a refusal, a hook, the budget); a row's class must come from it.
END_CLASSES = frozenset(
    "ok launch_failed auth quota_limit model_unavailable crash idle_timeout lease_lost "
    "budget_stopped permission_stall operator_stopped no_result refused unchecked "
    "cap_unenforced supervisor_missing lane_ended".split()
)


def test_the_table_carries_every_named_fault_once_with_an_outcome():
    names = [r["fault"] for r in ROWS]
    assert len(names) == len(set(names))
    assert set(NAMED) <= set(names)
    for r in ROWS:
        assert r["outcome"] and r["end_class"] in END_CLASSES and "next" in r, r["fault"]
        if "defect" in r:  # a gap names who owns it: a bug or task id, never free text
            assert r["defect"].replace("-", "").isalnum() and " " not in r["defect"], r["fault"]


# -- a faulty worker through the real driver -------------------------------------------------

PROCESS_ROWS = [
    r
    for r in ROWS
    if r["layer"] == "process" and r["state"] in ("failed", "exited") and "defect" not in r
]


@pytest.mark.parametrize("row", PROCESS_ROWS, ids=lambda r: r["fault"])
def test_a_faulty_worker_ends_in_a_recorded_status_and_leaks_nothing(row, driver, tmp_path):
    h = driver.start(spec(tmp_path, row["agent"]))
    assert not isinstance(h, L.Result)
    home = Path(h.private[0])
    events = [e.event for e in driver.events(h)]
    st = settled(driver, h)
    assert st.state == row["state"], st
    assert st.exit_code == row["exit_code"]
    assert st.exit_meaning == row["exit_meaning"]
    assert st.detail == row.get("detail", ""), st
    assert st.limit == row["limit"] and st.reset == row.get("reset", "")
    assert events == row["events"]
    assert st.skipped == row.get("skipped", 0) and st.dropped == 0
    assert driver.stop(h).ok
    assert_no_leak(h, home)


def test_exit_zero_without_a_result_is_not_reported_as_a_success(driver, tmp_path):
    """A worker that exits 0 without ever emitting a `settled` event must not read as a
    success: the status carries a no-result detail (Bda514554ae)."""
    h = driver.start(spec(tmp_path, "no_result"))
    assert not isinstance(h, L.Result)
    home = Path(h.private[0])
    events = [e.event for e in driver.events(h)]
    st = settled(driver, h)
    assert driver.stop(h).ok
    assert "settled" not in events
    assert not (st.state == "exited" and st.exit_code == 0 and not st.detail), (
        f"status {st.state!r} exit {st.exit_code} detail {st.detail!r}: identical to a success"
    )
    assert_no_leak(h, home)


@pytest.mark.parametrize(
    "row",
    [r for r in PROCESS_ROWS if r["next"].startswith("ddflow")],
    ids=lambda r: r["fault"],
)
def test_a_lane_that_stopped_on_a_fault_is_a_corpse_with_a_resume_move(row):
    """The worker is gone and its lease runs out: the sheet says stopped, never silently
    working, and the advisor prints the exact next call (the lane brief) and a claim remedy."""
    lane, item = f"lane-{row['agent']}", "FAULT-1"
    g = Log()
    g.task(item, "f.py")
    g.claim(lane, item, T0, "f.py")
    now = T0 + 5000  # past every TTL
    st, cfg, plan = build_inputs(g.events, now)
    (ln,) = LN.build(g.events, st, cfg, now, plan)
    assert ln.state == S.STOPPED_UNKNOWN
    assert f"ddflow claim {item}" in ln.remedy
    moves = LN.advise([ln], None, max_moves=5)
    assert [m.command for m in moves] == [row["next"].format(lane=lane)]
    assert moves[0].kind == "resume" and item in moves[0].text
    verdict = LN.recover_auto_decide(item, lane, salvageable=True)
    assert verdict.auto and verdict.effect == LN.AUTO_RESUME


def test_a_missing_key_refuses_before_any_process_or_home(driver, tmp_path, monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    r = driver.start(spec(tmp_path, "crash", env={"API_KEY": "NOT_SET_ANYWHERE"}))
    assert isinstance(r, L.Result) and r.status == "failed"
    assert "NOT_SET_ANYWHERE" in r.detail
    row = BY_FAULT["missing-auth-key"]
    assert row["state"] == "refused" and row["end_class"] == "launch_failed"


def test_a_missing_key_leaves_no_temporary_home(driver, tmp_path, monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    made: list[Path] = []
    real = lh.fsio.unused_dir

    def watch(prefix):
        d = real(prefix)
        made.append(d)
        return d

    monkeypatch.setattr(lh.fsio, "unused_dir", watch)
    r = driver.start(spec(tmp_path, "crash", env={"API_KEY": "NOT_SET_ANYWHERE"}))
    assert r.status == "failed" and made
    assert not any(d.exists() for d in made)


def test_silence_past_idle_returns_at_the_bound_and_the_stop_ends_it(driver, tmp_path):
    h = driver.start(spec(tmp_path, "silent"))
    home = Path(h.private[0])
    # the worker's first line waits for an interpreter to start, seconds on a loaded host: it
    # gets the fault bound, and the silence after it is what the short idle bound is about
    assert next(driver.events(h, idle_s=BOUND_S)).event == "started"
    t0 = time.monotonic()
    assert [e.event for e in driver.events(h, idle_s=0.3)] == []
    assert time.monotonic() - t0 < BOUND_S
    assert [e.event for e in driver.events(h, idle_s=0.2)] == []  # still silent: bounded again
    assert driver.status(h).state == "running"
    assert driver.stop(h).ok
    st = driver.status(h)
    assert st.state == "stopped"
    assert_no_leak(h, home)


def test_a_worker_that_ignores_cancel_is_killed_after_the_grace(driver, tmp_path):
    h = driver.start(spec(tmp_path, "deaf", stop_grace_s=0.4))
    home = Path(h.private[0])
    assert next(driver.events(h, idle_s=BOUND_S)).event == "started"
    assert driver.interrupt(h).ok  # sent...
    time.sleep(0.3)
    assert driver.status(h).state == "running"  # ...and ignored
    t0 = time.monotonic()
    assert driver.stop(h).ok
    assert time.monotonic() - t0 < BOUND_S
    st = driver.status(h)
    assert st.state == "stopped" and st.exit_code == -signal.SIGKILL
    assert_no_leak(h, home)


def test_a_duplicate_launch_is_refused_by_the_slot_before_any_process_or_home(
    driver, tmp_path, monkeypatch
):
    """The launcher's own `_start` (the one `launch` calls) holds the endpoint slot for the
    lane's life: the same lane launched twice is refused at the slot, starts nothing, and the
    slot is free again after the first lane's stop."""
    from types import SimpleNamespace

    from ddflow.services.lanes import capacity as CAP
    from ddflow.services.lanes import launch as LAUNCH

    pools = (CAP.Pool("ep-fault", 1),)
    monkeypatch.setattr(LAUNCH, "resolved_pools", lambda *a, **k: pools)
    req = SimpleNamespace(
        cat=None,
        cfg=SimpleNamespace(
            lanes=SimpleNamespace(endpoint_slots=1, slot_wait_s=0, external_consumers={})
        ),
    )
    tpl = SimpleNamespace(route="ep", model="m")
    starts = []
    real_start = driver.start
    monkeypatch.setattr(driver, "start", lambda sp: starts.append(sp.name) or real_start(sp))
    homes: list[Path] = []
    real_unused = lh.fsio.unused_dir

    def tracked(prefix):
        homes.append(real_unused(prefix))
        return homes[-1]

    monkeypatch.setattr(lh.fsio, "unused_dir", tracked)
    held: list = []
    try:
        one, slots = LAUNCH._start(req, tpl, driver, spec(tmp_path, "silent", lane="dup"))
        held.append((one, slots))
        assert starts == ["dup"]
        try:
            extra = LAUNCH._start(req, tpl, driver, spec(tmp_path, "silent", lane="dup"))
        except TimeoutError:
            pass
        else:  # not refused: keep the handle so the cleanup below stops it, then fail
            held.append(extra)
            pytest.fail("the duplicate launch was not refused by the endpoint slot")
        assert starts == ["dup"] and len(homes) == 1  # no second process, no second home
        home = Path(one.private[0])
        assert driver.stop(one).ok
        slots.close()
        assert_no_leak(one, home)
        two, slots2 = LAUNCH._start(req, tpl, driver, spec(tmp_path, "silent", lane="dup"))
        held.append((two, slots2))  # the slot is free again: nothing leaked it
        assert starts == ["dup", "dup"] and two.id != one.id
    finally:
        for h, stack in held:
            driver.stop(h)
            stack.close()


# -- the lease, the hook and the ledger -------------------------------------------------------


def seed(log, ids=("T1", "T2", "T3")):
    log.append("phase.added", "P1", {})
    for t in ids:
        log.append("task.added", t, {"parent": "P1", "globs": [f"src/{t}/*"]})


def test_two_workers_claiming_one_item_is_refused_naming_the_holder(log, cfg):
    seed(log)
    leases.acquire(log, cfg, "T1", holder="worker-a")
    with pytest.raises(leases.LeaseError) as exc:
        leases.acquire(log, cfg, "T1", holder="worker-b")
    assert exc.value.holder == "worker-a"
    assert "T2" in exc.value.alternatives  # the refusal names what to take instead
    assert [e.kind for e in log.read_all()].count("lease.acquired") == 1  # nothing half-taken


def test_a_lease_that_lapses_under_a_running_worker_is_never_stolen_silently(log, cfg):
    seed(log)
    cfg.lease.ttl_s = 1
    cfg.lease.grace_s = 0
    leases.acquire(log, cfg, "T1", holder="worker-a")
    time.sleep(1.2)
    with pytest.raises(leases.LeaseError, match="NOT stolen automatically"):
        leases.acquire(log, cfg, "T1", holder="worker-b")


def test_the_lane_sheet_names_a_running_worker_whose_lease_lapsed_and_the_hook_refuses_it(
    monkeypatch, tmp_path
):
    lane, item = "lane-lapsed", "T9"
    g = Log()
    g.task(item, "f.py")
    g.claim(lane, item, T0, "f.py")
    for now, want in ((T0 + 60, S.WORKING), (T0 + 5000, S.STOPPED_UNKNOWN)):
        st, cfg, plan = build_inputs(g.events, now)
        (ln,) = LN.build(g.events, st, cfg, now, plan)
        assert ln.state == want
    assert LN.advise([ln], None, max_moves=3)[0].command == f"ddflow lanes brief {lane}"
    # the worker process is still writing: the lane's own hook refuses every write
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: ([], []))
    code, msg = CK.verdict(tmp_path, lane, ["f.py"], tmp_path)
    assert code == CK.REFUSE and "holds no live lease: stop" in msg


def test_a_worker_with_no_result_reads_working_then_stale_then_stopped_never_forever_working():
    """A lease is the bound: a worker that exited 0 and recorded nothing is working only until
    its heartbeat is overdue, then stale, then stopped (reason unknown) with a resume move."""
    lane, item = "lane-quiet", "T8"
    g = Log()
    g.task(item, "f.py")
    g.claim(lane, item, T0, "f.py")
    cfg = Config()
    stale = cfg.lanes.stale_after_s or cfg.lease.ttl_s
    seen = []
    for now in (T0 + 30, T0 + stale + 1, T0 + cfg.lease.ttl_s + cfg.lease.grace_s + 1):
        st, cfg_, plan = build_inputs(g.events, now)
        (ln,) = LN.build(g.events, st, cfg_, now, plan)
        seen.append(ln.state)
    assert seen[0] == S.WORKING and seen[-1] == S.STOPPED_UNKNOWN
    assert set(seen) <= {S.WORKING, S.STALE, S.STOPPED_UNKNOWN}
    assert LN.advise([ln], None, max_moves=3)[0].kind == "resume"


def test_a_permission_outside_the_lease_is_refused_with_the_options(monkeypatch, tmp_path):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a/**"], []))
    code, msg = CK.verdict(tmp_path, "lane-x", ["other/b.py"], tmp_path)
    assert code == CK.REFUSE and "other/b.py" in msg and "outside the item's lease globs" in msg
    assert "ddflow wait --lease <glob>" in msg and "ddflow task add" in msg
    assert CK.verdict(tmp_path, "lane-x", ["/etc/passwd"], tmp_path)[0] == CK.REFUSE


def test_a_torn_lease_snapshot_is_rebuilt_from_the_log_and_the_call_judged(tmp_path):
    (tmp_path / ".ddflow").mkdir()  # a project with no lease in its log (Q373058f934)
    snap = leasesnap.path_of(tmp_path)
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text('{"schema": 1, "leases": {"T1": {"holder": "lane-x", "gl')  # torn mid-write
    code, msg = CK.verdict(tmp_path, "lane-x", ["src/a.py"], tmp_path)
    assert code == CK.REFUSE and "holds no live lease" in msg


# -- conformance and the budget: unavailable is never passed -----------------------------------

PARAMS = CF.Params(min_accuracy=0.9, min_calls=1, idle_s=0.3, lease_wait_s=0.5, tools=frozenset())
LAUNCH = L.LaunchSpec(name="t", argv=("fake",))


def outcome(rep: CF.Report, check: str) -> CF.Outcome:
    return next(o for o in rep.outcomes if o.check == check)


def test_a_lane_that_cannot_launch_grades_unavailable_and_is_never_admitted():
    lane = FakeLane(refuse=L.unavailable("no such harness here"))
    rep = CF.run("t", lane, LAUNCH, PARAMS)
    assert rep.level == 0 and outcome(rep, "launch").status == CF.UNAVAILABLE
    assert not CF.admits(rep, 1, PARAMS)
    assert all(o.status != CF.PASSED for o in rep.outcomes)


def test_a_worker_that_starts_nothing_fails_launch_instead_of_hanging():
    lane = FakeLane([], hang=True)
    t0 = time.monotonic()
    rep = CF.run("t", lane, LAUNCH, PARAMS)
    assert time.monotonic() - t0 < BOUND_S
    assert rep.level == 0 and outcome(rep, "launch").status == CF.FAILED


def test_a_worker_that_ignores_its_cancel_is_not_a_clean_stop():
    lane = FakeLane([("started", {})], ignore_stop=True, hang=True)
    rep = CF.run("t", lane, LAUNCH, PARAMS)
    launch = outcome(rep, "launch")
    assert launch.status == CF.FAILED and "did not stop cleanly" in launch.evidence
    assert rep.level == 0


def test_a_worker_that_keeps_working_after_its_lease_is_revoked_fails_lease_stop():
    lane = FakeLane([("started", {})], hang=True)
    revoked = []
    rep = CF.run(
        "t", lane, LAUNCH, PARAMS, hook_probe=lambda: True, revoke=lambda: revoked.append(1)
    )
    assert revoked == [1]
    stop = outcome(rep, "lease_stop")
    assert stop.status != CF.PASSED
    assert rep.level < CF.CHECKS.index("lease_stop") + 1


def test_a_lane_whose_usage_cannot_be_read_is_cap_unenforced_not_under_budget():
    records = []
    lane = FakeLane([("started", {}), ("usage", {"cost": "n/a"})], capabilities=("usage",))
    h = lane.start(L.LaunchSpec(name="t", argv=("fake",)))
    v = BS.enforce(lane, h, budget_usd=1.0, record=lambda k, d: records.append((k, d)))
    assert v.outcome == BS.CAP_UNENFORCED
    assert [k for k, _ in records] == [BS.RECORD_UNENFORCED]
    quiet = FakeLane([("started", {})], capabilities=("interrupt",))
    assert (
        BS.enforce(quiet, quiet.start(LAUNCH), budget_usd=1.0).outcome == BS.CAP_UNENFORCED
    )  # no usage capability: reported, never silently uncapped


def test_a_lane_over_budget_is_interrupted_once_and_recorded():
    records = []
    lane = FakeLane(
        [("started", {}), ("usage", {"cost": 0.6}), ("usage", {"cost": 0.6})],
        capabilities=("usage", "interrupt"),
    )
    calls = []
    lane.interrupt = lambda h: calls.append(h.id) or L.ok("sent")  # type: ignore[attr-defined]
    v = BS.enforce(lane, lane.start(LAUNCH), budget_usd=1.0, record=lambda k, d: records.append(k))
    assert v.outcome == BS.STOPPED and v.interrupts == 1 and len(calls) == 1
    assert records == [BS.RECORD_WARNED, BS.RECORD_STOPPED]
