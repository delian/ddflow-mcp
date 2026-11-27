"""Bbf2de58397: a ci run whose suite the owner watchdog ended at the run's overall deadline was
recorded FAILED ('exited 1', no failing test named). A run cut by its own deadline measured
nothing: it is unavailable with the deadline named (r-unavailable-not-pass), never a failure the
item must fix. The cut is told by the cut file the watchdog writes (the side channel the run
names in its env), never by the stage's output, which a test may fill with the same words. A
real verdict beside the cut -- a failing test it names, a second red hook, a red selection --
still fails. B897491a4c6: the watchdog's deadline starts after the suite-slot wait."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.services.ci import owner_watchdog as OW
from ddflow.services.ci import runner as R
from ddflow.services.ci import runner_stages as RS
from ddflow.services.cmdrunner import CommandRun

CMD = "pre-commit run --hook-stage pre-push"
SAID = f"ddflow: {OW.DEADLINE_PAST}"  # what the watchdog prints; a test may print it too
AT = 1234.5  #: the deadline this run handed its suite, on the fake clock below
DEADLINE = repr(AT)  # the cut file's token


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> FakeClock:
    """The watchdog's clock, just past the deadline: a test moves it, the host's uptime does not
    decide whether a cut counts."""
    fake = FakeClock(mono=AT + 1)
    monkeypatch.setattr(OW, "CLOCK", fake)
    return fake


def _hooks(*rows: tuple[str, str, str]) -> str:
    """pre-commit's report: one flush-left result line per hook, then its own output."""
    out = []
    for name, status, body in rows:
        out.append(f"{name}{'.' * 20}{status}")
        if status == "Failed":
            out += ["- hook id: " + name.split()[0], "- exit code: 1", "", body]
    return "\n".join(out) + "\n"


def _run(output: str, code: int = 1, *, cut: bool = False) -> CommandRun:
    return CommandRun("ran", command=CMD, code=code, out=output, kind=RS.CUT if cut else "")


def _scope() -> SimpleNamespace:
    return SimpleNamespace(
        scope="selected", tests=[], always=[], ok={}, why="", evidence=lambda sha: {}
    )


def _result(out: str, *, cut: bool, scope=None):
    return R._result(_run(out, cut=cut), "", CMD, "abc", "main", scope or _scope())


def test_regression_a_suite_cut_by_the_run_deadline_is_unavailable_not_failed():
    out = _hooks(("ruff check", "Passed", ""), ("tests", "Failed", f"........ [ 40%]\n{SAID}"))
    res = _result(out, cut=True)
    assert res.status == "unavailable", (res.status, res.reason)
    assert "deadline" in res.reason and "timeout_s" in res.reason, res.reason
    # No consumer may read a failure the status denies: only the checks that passed remain.
    assert [(c.id, c.ok) for c in res.checks] == [("ruff check", True)], res.checks


def test_output_that_only_says_the_words_is_no_cut():
    """No cut file, so no cut: a failing test that printed the watchdog's words at column 0."""
    out = _hooks(("tests", "Failed", f"----- Captured stdout call -----\n{SAID}\n1 failed"))
    res = _result(out, cut=False)
    assert res.status == "failed" and res.reason == f"{CMD} exited 1", res.reason


def test_a_cut_suite_that_already_named_a_failing_test_still_fails():
    out = _hooks(("tests", "Failed", f"FAILED tests/test_x.py::test_y - boom\n{SAID}"))
    assert _result(out, cut=True).status == "failed"


def test_a_second_red_hook_beside_the_cut_one_still_fails_the_run():
    out = _hooks(("ruff check", "Failed", "a.py:1:1: F401"), ("tests", "Failed", SAID))
    assert _result(out, cut=True).status == "failed"


def test_a_lone_red_lint_hook_while_the_suite_hook_was_cut_still_fails():
    """gitleaks failed on its own, then the suite hook was cut (pre-commit prints a hook's output
    under its own result line once it ends): gitleaks carries no abort, so the run is failed."""
    out = _hooks(("gitleaks", "Failed", "leaks found: 1"), ("tests", "Failed", f"....{SAID}"))
    assert _result(out, cut=True).status == "failed"


def test_a_second_red_hook_with_no_output_still_fails_the_run():
    out = _hooks(("tests", "Failed", SAID)) + "silent-hook" + "." * 20 + "Failed\n"
    assert _result(out, cut=True).status == "failed"


def test_a_selected_runs_cut_hook_stage_is_marked_no_verdict_too():
    scope = _scope()
    hooks = "the non-test hooks"
    scope.ok, scope.unran = {"hooks": False}, set()
    scope.why = f"selected 1 file; {hooks} failed, so the selected tests did not run"
    res = _result(_hooks(("ruff check", "Passed", ""), ("tests", "Failed", SAID)), cut=True, scope=scope)  # fmt: skip
    assert res.status == "unavailable", res.reason
    assert scope.unran == {"hooks"} and f"{hooks} could not run" in scope.why, scope.why
    assert res.scope["ran"] == {"hooks": "unavailable"}, res.scope


def _stages(monkeypatch, tmp_path: Path, outputs: list[tuple[int, str, bool]]):
    """Run the selected-then-always test stages, each stage's (exit, output, cut?) scripted; a
    cut stage writes the cut file, as its watchdog would."""
    cut_file = tmp_path / "cut"
    runs = iter(outputs)

    class Runner:
        def run(self, *_a, **_k):
            code, out, cut = next(runs)
            if cut:
                cut_file.write_text(DEADLINE)
            return CommandRun("ran", command="pytest", code=code, out=out)

    monkeypatch.setattr(RS, "CommandRunner", Runner)
    monkeypatch.setattr(RS, "_with_workers", lambda raw, *_a, **_k: raw)
    monkeypatch.setattr(RS, "stage_env", lambda _cfg: {})
    scope = _scope()
    scope.tests, scope.always = ["tests/test_x.py"], ["tests/test_guard.py"]
    scope.command, scope.always_command = "pytest tests/test_x.py", "pytest tests/test_guard.py"
    scope.ok, scope.unran, scope.why = {"hooks": True}, set(), "selected 1 file"
    env = {OW.CUT_FILE_VAR: str(cut_file), OW.DEADLINE_VAR: DEADLINE}
    hooks = _run(_hooks(("ruff check", "Passed", "")), code=0)
    p, prefix, _spent = RS._run_test_stages(None, None, scope, 600, {}, None, (hooks, 1.0), scope.unran, False, env)  # fmt: skip
    scope.result = R._result(p, prefix, CMD, "abc", "main", scope)
    return scope


def test_a_test_stage_cut_after_the_hooks_passed_is_unavailable_too(monkeypatch, tmp_path):
    scope = _stages(monkeypatch, tmp_path, [(0, "1 passed", False), (1, f"...{SAID}\n", True)])
    res = scope.result
    assert res.status == "unavailable", (res.status, res.reason)
    assert all(c.ok for c in res.checks), res.checks
    assert scope.unran == {"always"} and "could not run" in scope.why, scope.why


def test_a_red_selection_followed_by_cut_guards_still_fails(monkeypatch, tmp_path):
    scope = _stages(monkeypatch, tmp_path, [(1, "1 failed", False), (1, f"...{SAID}\n", True)])
    res = scope.result
    assert res.status == "failed", (res.status, res.reason)
    assert any(not c.ok and c.id.startswith("selected") for c in res.checks), res.checks
    assert "selected" not in scope.unran and "always" in scope.unran, scope.unran


def test_a_stage_that_printed_the_words_but_was_not_cut_stays_red(monkeypatch, tmp_path):
    scope = _stages(monkeypatch, tmp_path, [(0, "1 passed", False), (1, f"{SAID}\n1 failed", False)])  # fmt: skip
    assert scope.result.status == "failed" and scope.unran == set(), scope.unran


def test_the_watchdog_writes_the_cut_file_only_for_the_deadline(monkeypatch, tmp_path):
    monkeypatch.setattr(OW.PROC, "hard_exit", lambda code: None)
    monkeypatch.setitem(OW._state, "stderr_fd", None)
    gone, past = tmp_path / "gone", tmp_path / "past"
    OW._abort(OW.OWNER_GONE, str(gone), AT)
    OW._abort(OW.DEADLINE_PAST, str(past), AT)
    assert not gone.exists() and past.read_text().strip() == DEADLINE
    assert OW.was_cut({OW.CUT_FILE_VAR: str(past), OW.DEADLINE_VAR: DEADLINE})


def test_a_cut_file_some_test_wrote_is_not_this_runs_cut(tmp_path):
    """Only this run's watchdog writes this run's deadline: another content (a test's write, a
    watchdog armed with another deadline) is no cut, and a stage starts with no file."""
    path = tmp_path / "cut"
    env = {OW.CUT_FILE_VAR: str(path), OW.DEADLINE_VAR: DEADLINE}
    for other in (b"x", repr(99.0).encode(), b"\xff\xfe"):
        path.write_bytes(other)
        assert not OW.was_cut(env)
    path.write_text(DEADLINE)
    OW.clear_cut(env)
    assert not path.exists() and not OW.was_cut(env)


def test_regression_the_watchdog_deadline_starts_after_the_suite_slot_wait(monkeypatch, tmp_path):
    """B897491a4c6: the queue wait never comes off the budget (B4f35548c0a), so the deadline the
    suite is handed is budget seconds from when the checks start, not from before the wait. The
    cut file lives in a directory private to the run, outside the checkout, gone afterwards."""
    now = {"t": 100.0}
    monkeypatch.setattr(R, "CLOCK", SimpleNamespace(monotonic=lambda: now["t"]))
    tree = tmp_path / "tree"
    (tree / R.CUT_FILE).mkdir(parents=True)  # a project path of that name is never touched

    @contextmanager
    def hold(*_a, **_k):
        now["t"] += 5000.0  # queued behind other suites
        yield

    seen = {}

    def execute(*_a, env_extra=None, **_k):
        seen.update(env_extra or {})
        seen["dir_there"] = Path(env_extra[OW.CUT_FILE_VAR]).parent.is_dir()
        return _run("", code=0), "", 1.0

    monkeypatch.setattr(R.SL, "hold", hold)
    monkeypatch.setattr(R, "_execute", execute)
    R._run_locked(None, "h", tree, CMD, None, 60, None, {}, True, {"X": "1"})
    assert float(seen[OW.DEADLINE_VAR]) == 5100.0 + 60 and seen["X"] == "1"
    cut = Path(seen[OW.CUT_FILE_VAR])
    assert seen["dir_there"] and tree not in cut.parents and not cut.parent.exists()
    assert (tree / R.CUT_FILE).is_dir()


def test_a_stage_that_exits_other_than_the_watchdogs_1_is_never_cut(tmp_path):
    cut = tmp_path / "cut"
    cut.write_text(DEADLINE)
    env = {OW.CUT_FILE_VAR: str(cut), OW.DEADLINE_VAR: DEADLINE}
    assert RS._mark_cut(CommandRun("ran", code=2, out="x"), env).kind == ""
    assert RS._mark_cut(CommandRun("ran", code=1, out="x"), env).kind == RS.CUT


def test_a_cut_file_read_before_the_deadline_is_no_cut(tmp_path, monkeypatch):
    """The run checks, on its own clock, that the deadline has passed: the same file and env are
    no cut before it and a cut from it on."""
    fake = FakeClock(mono=AT - 1)
    monkeypatch.setattr(OW, "CLOCK", fake)
    path = tmp_path / "cut"
    path.write_text(DEADLINE)
    env = {OW.CUT_FILE_VAR: str(path), OW.DEADLINE_VAR: DEADLINE}
    assert not OW.was_cut(env)
    fake.advance(1)
    assert OW.was_cut(env)


def test_a_red_hook_named_like_an_added_check_still_fails_the_run():
    for name in ("command", "selected tests (lint)"):
        out = _hooks((name, "Failed", "boom"), ("tests", "Failed", SAID))
        assert _result(out, cut=True).status == "failed", name
