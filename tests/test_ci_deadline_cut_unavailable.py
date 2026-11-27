"""Bbf2de58397: a ci run whose suite the owner watchdog ended at the run's overall deadline was
recorded FAILED ('exited 1', no failing test named). A run cut by its own deadline measured
nothing: it is unavailable with the deadline named (r-unavailable-not-pass), never a failure the
item must fix. A real failure beside the cut -- a failing test it names, or another hook that
failed on its own -- still fails."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ddflow.services.ci import runner as R
from ddflow.services.ci import runner_stages as RS
from ddflow.services.ci.owner_watchdog import DEADLINE_PAST, DEADLINE_VAR
from ddflow.services.cmdrunner import CommandRun

CMD = "pre-commit run --hook-stage pre-push"
CUT = f"ddflow: {DEADLINE_PAST}"


def _hooks(*rows: tuple[str, str, str]) -> str:
    """pre-commit's report: one flush-left result line per hook, then its own output."""
    out = []
    for name, status, body in rows:
        out.append(f"{name}{'.' * 20}{status}")
        if status == "Failed":
            out += ["- hook id: " + name.split()[0], "- exit code: 1", "", body]
    return "\n".join(out) + "\n"


def _run(output: str, code: int = 1) -> CommandRun:
    return CommandRun("ran", command=CMD, code=code, out=output)


def _scope() -> SimpleNamespace:
    return SimpleNamespace(
        scope="selected", tests=[], always=[], ok={}, why="", evidence=lambda sha: {}
    )


def test_regression_a_suite_cut_by_the_run_deadline_is_unavailable_not_failed():
    out = _hooks(
        ("ruff check", "Passed", ""),
        ("tests", "Failed", f"........ [ 40%]\n{CUT}"),
    )
    res = R._result(_run(out), "", CMD, "abc", "main", _scope())
    assert res.status == "unavailable", (res.status, res.reason)
    assert "deadline" in res.reason and "timeout_s" in res.reason, res.reason
    # No consumer may read a failure the status denies: only the checks that passed remain.
    assert [(c.id, c.ok) for c in res.checks] == [("ruff check", True)], res.checks


def test_a_cut_suite_that_already_named_a_failing_test_still_fails():
    out = _hooks(("tests", "Failed", f"FAILED tests/test_x.py::test_y - boom\n{CUT}"))
    res = R._result(_run(out), "", CMD, "abc", "main", _scope())
    assert res.status == "failed", res.reason


def test_another_hook_that_failed_on_its_own_still_fails_the_run():
    out = _hooks(
        ("ruff check", "Failed", "a.py:1:1: F401 unused import"),
        ("tests", "Failed", CUT),
    )
    res = R._result(_run(out), "", CMD, "abc", "main", _scope())
    assert res.status == "failed", res.reason


def test_a_plain_failure_without_the_cut_is_unchanged():
    out = _hooks(("tests", "Failed", "1 failed"))
    res = R._result(_run(out), "", CMD, "abc", "main", _scope())
    assert res.status == "failed" and res.reason == f"{CMD} exited 1"


def _stages(monkeypatch, outputs: list[tuple[int, str]]) -> SimpleNamespace:
    """Run the selected-then-always test stages with each stage's (exit, output) scripted."""
    runs = iter(outputs)

    class Runner:
        def run(self, *_a, **_k):
            code, out = next(runs)
            return CommandRun("ran", command="pytest", code=code, out=out)

    monkeypatch.setattr(RS, "CommandRunner", Runner)
    monkeypatch.setattr(RS, "_with_workers", lambda raw, *_a, **_k: raw)
    monkeypatch.setattr(RS, "stage_env", lambda _cfg: {})
    scope = _scope()
    scope.tests, scope.always = ["tests/test_x.py"], ["tests/test_guard.py"]
    scope.command, scope.always_command = "pytest tests/test_x.py", "pytest tests/test_guard.py"
    scope.ok, scope.unran, scope.why = {"hooks": True}, set(), "selected 1 file"
    hooks = _run(_hooks(("ruff check", "Passed", "")), code=0)
    p, prefix, _spent = RS._run_test_stages(None, None, scope, 600, {}, None, (hooks, 1.0), scope.unran, False)  # fmt: skip
    scope.result = R._result(p, prefix, CMD, "abc", "main", scope)
    return scope


def test_a_test_stage_cut_after_the_hooks_passed_is_unavailable_too(monkeypatch):
    scope = _stages(monkeypatch, [(0, "1 passed"), (1, f"..... [ 10%]\n{CUT}\n")])
    res = scope.result
    assert res.status == "unavailable", (res.status, res.reason)
    assert all(c.ok for c in res.checks), res.checks
    assert scope.unran == {"always"} and "could not run" in scope.why, scope.why


def test_a_red_selection_followed_by_cut_guards_still_fails(monkeypatch):
    """The selection reached its own red verdict (output failed_tests cannot parse); only the
    guards after it were cut. The run is failed, the selection's failure kept."""
    scope = _stages(monkeypatch, [(1, "1 failed"), (1, f"..... [ 10%]\n{CUT}\n")])
    res = scope.result
    assert res.status == "failed", (res.status, res.reason)
    assert any(not c.ok and c.id.startswith("selected") for c in res.checks), res.checks
    assert "selected" not in scope.unran and "always" in scope.unran, scope.unran


def test_regression_the_watchdog_deadline_starts_after_the_suite_slot_wait(monkeypatch):
    """B897491a4c6: the queue wait never comes off the budget (B4f35548c0a), so the deadline the
    suite is handed is budget seconds from when the checks start, not from before the wait."""
    now = {"t": 100.0}
    monkeypatch.setattr(R, "CLOCK", SimpleNamespace(monotonic=lambda: now["t"]))

    @contextmanager
    def hold(*_a, **_k):
        now["t"] += 5000.0  # queued behind other suites
        yield

    seen = {}

    def execute(*_a, env_extra=None, **_k):
        seen.update(env_extra or {})
        return _run("", code=0), "", 1.0

    monkeypatch.setattr(R.SL, "hold", hold)
    monkeypatch.setattr(R, "_execute", execute)
    R._run_locked(None, "h", None, CMD, None, 60, None, {}, True, {"X": "1"})
    assert float(seen[DEADLINE_VAR]) == 5100.0 + 60 and seen["X"] == "1"


def test_a_test_that_merely_quotes_the_abort_line_is_not_a_cut():
    """A failing assertion that echoes the phrase (indented, inside other text) is the test's own
    red verdict, not the watchdog's abort."""
    # pytest prints assertion echoes only in its end-of-session report, beside the summary line.
    quoted = (
        f"E       AssertionError: assert '{CUT}' in out\nE   {CUT}\n"
        "FAILED tests/test_x.py::test_y - AssertionError"
    )
    out = _hooks(("tests", "Failed", quoted))
    res = R._result(_run(out), "", CMD, "abc", "main", _scope())
    assert res.status == "failed", res.reason


def test_a_stage_whose_output_names_a_failing_test_is_not_marked_cut(monkeypatch):
    scope = _stages(monkeypatch, [(0, "1 passed"), (1, f"FAILED tests/test_guard.py::t - x\n{CUT}\n")])  # fmt: skip
    assert scope.result.status == "failed" and "always" not in scope.unran, scope.unran


def test_a_selected_runs_hook_stage_cut_is_marked_no_verdict_too():
    """The initial pre-commit stage of a selected run was itself cut (a hook ran an armed pytest):
    the stage evidence must say no verdict, like the result."""
    scope = _scope()
    hooks = "the non-test hooks"
    scope.ok, scope.unran = {"hooks": False}, set()
    scope.why = f"selected 1 file; {hooks} failed, so the selected tests did not run"
    out = _hooks(("ruff check", "Passed", ""), ("tests", "Failed", CUT))
    res = R._result(_run(out), "", CMD, "abc", "main", scope)
    assert res.status == "unavailable", res.reason
    assert scope.unran == {"hooks"} and f"{hooks} could not run" in scope.why, scope.why
    assert res.scope["ran"] == {"hooks": "unavailable"}, res.scope


def test_a_hook_that_failed_on_its_own_keeps_its_stage_failed():
    scope = _scope()
    scope.ok, scope.unran, scope.why = {"hooks": False}, set(), "the non-test hooks failed"
    out = _hooks(("ruff check", "Failed", "a.py:1:1: F401"), ("tests", "Failed", CUT))
    res = R._result(_run(out), "", CMD, "abc", "main", scope)
    assert res.status == "failed" and scope.unran == set(), (res.status, scope.unran)


def test_the_abort_right_after_unterminated_progress_on_the_other_stream_is_a_cut():
    """As in the real logs: the abort (stderr) follows pytest's progress dots (stdout) on one line,
    whether the hook's pipe merged them or CommandRun.output joined out and err."""
    res = R._result(
        CommandRun("ran", command=CMD, code=1, out=".....", err=CUT + "\n"),
        "", CMD, "abc", "main", _scope(),
    )  # fmt: skip
    assert res.status == "unavailable", res.reason
    merged = _hooks(("tests", "Failed", f"....................{CUT}\n{CUT}\nF{CUT}"))
    assert R._result(_run(merged), "", CMD, "abc", "main", _scope()).status == "unavailable"


@pytest.mark.parametrize(
    "row",
    [
        f"tests/test_ci_runner.py {CUT}",
        f"........          [ 42%]{CUT}",
        f"tests/t.py ..F{CUT}",
        f"tests/test_a.py ....                                        {CUT}",
    ],
)
def test_the_abort_after_any_part_of_pytests_progress_line_is_a_cut(row):
    res = R._result(_run(_hooks(("tests", "Failed", row))), "", CMD, "abc", "main", _scope())
    assert res.status == "unavailable", res.reason


@pytest.mark.parametrize("row", [f"INFO {CUT}", f"note: {CUT}", f"  {CUT}", f"'{CUT}'"])
def test_other_text_before_the_phrase_is_not_a_cut(row):
    res = R._result(_run(_hooks(("tests", "Failed", row))), "", CMD, "abc", "main", _scope())
    assert res.status == "failed", res.reason
