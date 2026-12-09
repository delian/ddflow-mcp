"""Bbf2de58397: a ci run whose suite the owner watchdog ended at the run's deadline was recorded
FAILED ('exited 1', no failing test named). A run cut by its own deadline measured nothing.

The run's own timeout judges that (it kills the process group and records unavailable), so the
watchdog is armed `OW.PARENT_FIRST_S` AFTER the timeout of the stage it watches and only ends a
suite the run did not (D-ci-deadline-cut-parent-timeout): nothing the measured process writes or
prints says a run was cut. B897491a4c6: each stage is armed when it starts, so the suite-slot
wait and the time earlier stages took never move its watchdog before its timeout."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.services.ci import owner_watchdog as OW
from ddflow.services.ci import runner as R
from ddflow.services.ci import runner_stages as RS
from ddflow.services.cmdrunner import TIMEOUT, CommandRun

CMD = "pre-commit run --hook-stage pre-push"
BUDGET = 600


class Suite:
    """A stage that never ends by itself: whichever deadline comes first ends it, the watchdog's
    (exit 1, no test named) or the run's own timeout, at ``takes`` seconds or later."""

    def __init__(self, clock: FakeClock, *takes: float):
        self.clock, self.takes, self.armed, self.timeouts = clock, list(takes), [], []

    def __call__(self):
        return self

    def run(self, _declared, *, env, timeout_s, **_kw):
        started, deadline = self.clock.monotonic(), float(env[OW.DEADLINE_VAR])
        self.armed.append(deadline - started - timeout_s)
        self.timeouts.append(timeout_s)
        takes = self.takes.pop(0)
        if takes < min(timeout_s, deadline - started):
            self.clock.advance(takes)
            return CommandRun("ran", command=CMD, code=0, out="", elapsed_s=takes)
        if deadline - started <= timeout_s:
            said = f"ddflow: {OW.DEADLINE_PAST}"
            return CommandRun("ran", command=CMD, code=1, out=said, elapsed_s=deadline - started)
        self.clock.advance(timeout_s)
        why = f"timed out after {timeout_s}s"
        return CommandRun("unavailable", kind=TIMEOUT, reason=why, elapsed_s=timeout_s)


def _fakes(monkeypatch, *takes: float) -> Suite:
    clock = FakeClock(mono=100.0)
    suite = Suite(clock, *takes)
    for module in (OW, R):
        monkeypatch.setattr(module, "CLOCK", clock)
    monkeypatch.setattr(RS, "CommandRunner", suite)
    monkeypatch.setattr(RS, "_with_workers", lambda raw, *_a, **_k: raw)
    monkeypatch.setattr(RS, "stage_env", lambda _cfg: {})
    return suite


def test_regression_a_suite_cut_by_the_run_deadline_is_unavailable_not_failed(repo, monkeypatch):
    """The whole path of `ddflow ci run`: the time before the command starts (a queue wait) must
    not bring the watchdog before the run's own timeout."""
    from conftest import run_cli

    from ddflow.config import Config

    run_cli(repo, "init")
    suite = _fakes(monkeypatch, 10_000)

    queued = []

    @contextmanager
    def hold(*_a, **_k):
        suite.clock.advance(5000)  # queued behind other suites
        queued.append(5000)
        yield

    monkeypatch.setattr(R.SL, "hold", hold)
    monkeypatch.setattr(R, "_needs_suite_slot", lambda *_a, **_k: True)  # a whole-suite command
    cfg = Config.load(repo)
    cfg.ci.command = "sleep 10000"  # the project's own command: never run, the runner is a fake
    res = R.run(repo, cfg, timeout_s=BUDGET)
    assert queued, "the run never queued for the suite slot"
    assert res.status == "unavailable", (res.status, res.reason)
    assert "timed out" in res.reason and "timeout_s" in res.reason, res.reason
    assert suite.armed == [OW.PARENT_FIRST_S]


def test_a_later_stage_given_more_than_what_is_left_is_still_ended_by_the_run(monkeypatch):
    """Later stages get 60 s at least, past the run's budget: their watchdog moves with them."""
    suite = _fakes(monkeypatch, 10_000, 10_000)
    scope = SimpleNamespace(
        scope="selected", tests=["tests/test_x.py"], always=["tests/test_guard.py"],
        command="pytest tests/test_x.py", always_command="pytest tests/test_guard.py",
        ok={"hooks": True}, unran=set(), why="selected 1 file",
    )  # fmt: skip
    hooks = (CommandRun("ran", command=CMD, code=0, out="", elapsed_s=BUDGET - 1), BUDGET - 1)
    p, _before, _spent = RS._run_test_stages(
        None, None, scope, BUDGET, {}, None, hooks, scope.unran, False
    )
    assert p.kind == TIMEOUT and "selected" in scope.unran
    assert suite.timeouts == [60]  # 1 s of the budget is left: the floor is what it is given
    assert suite.armed == [OW.PARENT_FIRST_S]


def test_a_failing_suite_that_prints_the_watchdogs_words_stays_failed():
    """No output and no file turns a red exit into 'unavailable'."""
    scope = SimpleNamespace(
        scope="selected", tests=[], always=[], ok={}, why="", evidence=lambda sha: {}
    )
    out = f"tests{'.' * 20}Failed\n- hook id: tests\n\nddflow: {OW.DEADLINE_PAST}\n"
    res = R._result(CommandRun("ran", command=CMD, code=1, out=out), "", CMD, "abc", "main", scope)
    assert res.status == "failed", (res.status, res.reason)


def test_a_real_suite_past_the_budget_is_unavailable(repo):
    """Real processes: the run's timeout ends the command before any watchdog would."""
    from conftest import run_cli

    from ddflow.config import Config

    run_cli(repo, "init")
    res = R.run(repo, Config.load(repo), command="sleep 30", timeout_s=2)
    assert res.status == "unavailable" and "timed out" in res.reason, (res.status, res.reason)
