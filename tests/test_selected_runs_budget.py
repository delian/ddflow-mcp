"""Selected test runs draw from the host's pool of test workers like whole suites do
(TS-selected-runs-budget): seven runs at once took 96 workers each and the host to load 234."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters.fakes.host_resources import FakeHostResources
from ddflow.adapters.host_resources import Resources
from ddflow.config import Config
from ddflow.services import suitelock as SL
from ddflow.services import workerpool as WP
from ddflow.services import workers as WK
from ddflow.services.ci import runner as R
from ddflow.services.ci import runner_stages as RS
from ddflow.services.cmdrunner import CommandRun, CommandRunner
from ddflow.services.gates import runner as GR
from ddflow.services.gates.defs import GateDef

HOOKS = (CommandRun("ran", code=0, elapsed_s=1.0), 1.0)


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    """A quiet host of 192 cores without a quota, whatever runs these tests."""
    monkeypatch.setattr(WK, "HostProbe", lambda: FakeHostResources(Resources(cpu_cores=None)))
    monkeypatch.setattr(WK.os, "cpu_count", lambda: 192)
    quiet = SimpleNamespace(sample=lambda: {"load": 0.0, "memory_free_frac": 1.0})
    monkeypatch.setattr(WK.S, "HostSignals", lambda: quiet)


@pytest.fixture
def ran(monkeypatch):
    """Every command the runner is given, with what the pool held then; nothing is started."""
    seen: list[SimpleNamespace] = []

    def run(self, declared, **kw):
        n = re.search(r"-n (\d+)", declared.line)
        seen.append(
            SimpleNamespace(
                line=declared.line,
                n=int(n.group(1)) if n else 0,
                held=_held(),
                timeout_s=kw["timeout_s"],
            )
        )
        return CommandRun(
            "ran", command=declared.line, code=0, out="1 passed in 0.01s", elapsed_s=2.0
        )

    monkeypatch.setattr(CommandRunner, "run", run)
    return seen


def _held() -> int:
    return sum(h.units for h in WP._held(SL.state_dir() / WP.DIR))


def _cfg(*, wait=0.0, top=96) -> Config:
    cfg = Config()
    cfg.ci.max_workers = top
    cfg.ci.suite_wait_s = wait
    return cfg


def _files(n: int, stem="test_g") -> str:
    return " ".join(f"tests/{stem}{i}.py" for i in range(n))


def _scope(*, selected=0, always=0) -> SimpleNamespace:
    def cmd(n, stem):
        return f"pytest -n {{workers}} {_files(n, stem)}" if n else ""

    return SimpleNamespace(
        scope="selected", tests=[1] * selected, always=[1] * always, ok={"hooks": True}, why="",
        command=cmd(selected, "test_s"), always_command=cmd(always, "test_g"), always_s=0.0,
        unran=set(),
    )  # fmt: skip


def _stages(cfg, scope, budget=600, tick=None):
    return RS._run_test_stages(cfg, Path("."), scope, budget, {}, tick, HOOKS, scope.unran, False)


class _Beside:
    """Another run that holds ``n`` workers until it is let go."""

    def __init__(self, n: int) -> None:
        self.n, self.ready, self.done = n, threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        cfg = _cfg(top=self.n)
        with WP.draw(cfg, self.n, "beside", SL.state_dir(), say=lambda _t: None):
            self.ready.set()
            self.done.wait(60)

    def __enter__(self) -> _Beside:
        self.thread.start()
        assert self.ready.wait(20)
        return self

    def __exit__(self, *exc: object) -> None:
        self.done.set()
        self.thread.join()


def test_a_run_of_guards_alone_draws_its_workers(ran):
    """TS-fork-server's ci: 0 selected files, 146 guards at 96 workers beside a whole suite."""
    with _Beside(96):
        p, _before, _spent = _stages(_cfg(), _scope(always=146))
    assert p.ran and [(r.n, r.held) for r in ran] == [(24, 96 + 24)]
    assert _held() == 0


def test_a_run_alone_gets_all_it_can_use_and_draws_once_for_its_stages(ran):
    _stages(_cfg(), _scope(selected=30, always=146))
    assert [(r.n, r.held) for r in ran] == [(30, 96), (96, 96)]


def test_a_run_of_few_files_holds_no_more_than_it_can_use(ran):
    _stages(_cfg(), _scope(selected=3))
    assert [(r.n, r.held) for r in ran] == [(3, 3)]


def test_many_runs_together_stay_within_the_budget(monkeypatch):
    cfg, lock, now, peak, counts = _cfg(wait=60), threading.Lock(), [0], [0], []

    def run(self, declared, **kw):
        n = int(re.search(r"-n (\d+)", declared.line).group(1))
        with lock:
            counts.append(n)
            now[0] += n
            peak[0] = max(peak[0], now[0])
        time.sleep(0.3)
        with lock:
            now[0] -= n
        return CommandRun(
            "ran", command=declared.line, code=0, out="1 passed in 0.01s", elapsed_s=0.3
        )

    monkeypatch.setattr(CommandRunner, "run", run)
    runs = [threading.Thread(target=_stages, args=(cfg, _scope(selected=99))) for _ in range(9)]
    for t in runs:
        t.start()
    for t in runs:
        t.join(60)
    assert len(counts) == 9 and min(counts) >= 8
    assert peak[0] <= WK.budget(cfg) == 144


def test_a_run_that_gets_no_workers_is_unavailable_and_no_test_ran(ran):
    scope = _scope(selected=20, always=5)
    with _Beside(144):
        p, _before, _spent = _stages(_cfg(), scope)
    assert (p.ran, ran) == (False, []) and "test workers" in p.reason and "beside" in p.reason
    assert scope.unran == {"selected", "always"} and scope.ok["hooks"]
    said = "the selected tests could not run, so the always-run guards did not run"
    assert said in scope.why
    res = R._unfinished(p, "ddflow ci run", "abc", None)
    assert res.status == "unavailable", (res.status, res.reason)


def test_the_wait_is_no_part_of_the_runs_time_renews_the_lease_and_is_recorded(ran):
    beats: list[int] = []
    scope = _scope(selected=20)
    with _Beside(144) as other:
        threading.Timer(0.9, other.done.set).start()
        p, _before, spent = _stages(
            _cfg(wait=30), scope, budget=100, tick=(lambda: beats.append(1), 0.1)
        )
    assert p.ran and beats
    assert ran[0].timeout_s == 99 and spent == 3.0  # the hooks' second and the run's own two
    assert scope.queued_s >= 0.5


@pytest.mark.parametrize("frees", [True, False], ids=["workers free in time", "none free"])
def test_the_wait_reaches_the_result_of_the_ci_run(ran, tmp_path, frees):
    """`waited_s` of the gate's evidence: the rate that predicts a run's cost takes it out."""
    scope = _scope(selected=20)
    scope.skip, scope.ok = "tests", {}
    with _Beside(144) as other:
        if frees:
            threading.Timer(0.9, other.done.set).start()
        cfg = _cfg(wait=30 if frees else 0.3)
        p, _prefix, waited, elapsed = R._run_locked(
            cfg, "me", tmp_path, "true", scope, 100, None, {}, False
        )
    assert waited == pytest.approx(scope.queued_s, abs=1e-5) and waited >= 0.25
    assert [r.timeout_s for r in ran] == ([100, 98] if frees else [100])
    assert elapsed == (4.0 if frees else 2.0)  # what the commands took, not the line
    assert p.ran is frees


def test_a_stage_that_names_its_own_worker_count_draws_nothing(ran):
    scope = _scope()
    scope.command = "pytest -n 1 tests/test_a.py"
    with _Beside(144):
        p, _before, _spent = _stages(_cfg(), scope)
    assert p.ran and ran[0].held == 144


def test_a_run_that_holds_the_suite_slot_has_drawn_already(ran):
    cfg = _cfg()
    with SL.hold(cfg, "me"):
        assert _held() == 96
        RS._run_test_stages(cfg, Path("."), _scope(selected=200), 600, {}, None, HOOKS, set(), True)
    assert [(r.n, r.held) for r in ran] == [(96, 96)]


def test_a_selected_run_inside_another_run_is_counted_and_does_not_wait(ran):
    """Started in the same thread as a run that holds the whole pool: both may test at once."""
    with WP.draw(_cfg(top=144), 144, "outer", SL.state_dir(), say=lambda _t: None):
        p, _before, _spent = _stages(_cfg(wait=60), _scope(selected=99))
    assert p.ran and [(r.n, r.held) for r in ran] == [(8, 144 + 8)]


# -- the unit_tests gate ------------------------------------------------------


def _gate(command: str) -> GateDef:
    return GateDef(id="unit_tests", title="t", command=command)


def _run_gate(cfg, command, tmp_path):
    return GR.run_command_gate(_gate(command), tmp_path, cfg=cfg)


def test_a_selected_unit_tests_gate_draws_too(ran, tmp_path):
    with _Beside(96):
        outcome, ev = _run_gate(_cfg(), f"pytest -n {{workers}} {_files(40)}", tmp_path)
    assert outcome == "passed", ev
    assert [(r.n, r.held) for r in ran] == [(24, 120)]
    assert ev["workers"]["granted"] == 24 and "waited_s" in ev


@pytest.mark.parametrize("command, n", [("-n auto", 24), ("-n 4", 4)])
def test_a_gate_that_says_auto_gets_what_was_granted_and_a_number_stays(ran, tmp_path, command, n):
    """`-n auto` is one worker per core: beside a grant of 24 it would start 192."""
    with _Beside(96):
        outcome, ev = _run_gate(_cfg(), f"pytest {command} {_files(40)}", tmp_path)
    assert outcome == "passed", ev
    assert [(r.n, r.held) for r in ran] == [(n, 120 if n == 24 else 96)]


def test_a_selected_gate_without_workers_is_unavailable(ran, tmp_path):
    with _Beside(144):
        outcome, ev = _run_gate(_cfg(), f"pytest -n {{workers}} {_files(40)}", tmp_path)
    assert outcome == "unavailable" and "test workers" in ev["reason"] and ran == []


def test_a_gate_with_no_worker_count_neither_draws_nor_waits(ran, tmp_path):
    with _Beside(144):
        outcome, ev = _run_gate(_cfg(), "pytest tests/test_a.py", tmp_path)
    assert outcome == "passed" and "waited_s" not in ev


def test_a_gate_that_is_a_ci_run_leaves_the_draw_to_it(ran, tmp_path):
    with _Beside(144):
        outcome, _ev = _run_gate(_cfg(), "ddflow ci run", tmp_path)
    assert outcome == "passed" and ran[0].held == 144


def test_a_merge_does_not_queue_for_test_workers(ran):
    """The whole-tree checks of a landing: a merge never waits for other agents' tests."""
    from ddflow.services.ci import tree_guards as TG

    check = TG.Check("tree", "the tree check", "pytest -n {workers} tests/test_a.py")
    with _Beside(144):
        scope, _p, _out = RS.run_tree_checks(_cfg(), Path("."), [check], 600)
    assert scope.ok == {"tree": True} and ran[0].n == 1
