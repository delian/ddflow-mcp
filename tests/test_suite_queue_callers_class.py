"""The suite queue's class and tree scope are passed from the real callers
(DX-suite-queue-callers-pass-class): a full-suite ci run queues as `ci:full`, a selected item's
run as `ci:selected`, and a phase's closing full-suite run names the `phase` class so the holder
label's `[suites].class_patterns` does not have to guess it."""

from __future__ import annotations

from types import SimpleNamespace as NS

from ddflow.config import Config
from ddflow.services.ci import runner


def _hold(monkeypatch, *_reads: float):
    """Fake `SL.hold` and `_execute` so `runner.run` can reach the hold without touching the
    host-wide lock, and capture the (scope, klass) the ci run passes `SL.hold`."""

    class Hold:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    holds: list[tuple] = []

    def fake_hold(*a, **k):
        holds.append((k.get("scope"), k.get("klass")))
        return Hold()

    def fake_execute(*a, **k):
        return NS(kind="ran", ran=True, code=0, output="", elapsed_s=0), "", 0.0

    monkeypatch.setattr(runner.SL, "hold", fake_hold)
    monkeypatch.setattr(runner, "_execute", fake_execute)
    return holds


def _run(monkeypatch, scope):
    """Call `runner.run` along the suite-slot path, with `_plan` producing ``scope``."""
    monkeypatch.setattr(runner, "_plan", lambda *a, **k: ("c", scope))

    class Tree:
        def __enter__(self):
            return "/tree", None

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(runner, "merge_tree", lambda *a, **k: Tree())
    monkeypatch.setattr(runner, "_stale_pins", lambda *a, **k: "")
    monkeypatch.setattr(runner, "_needs_suite_slot", lambda *a, **k: True)
    monkeypatch.setattr(runner, "tool_missing", lambda c: "")
    monkeypatch.setattr(runner, "resolve_command", lambda *a: ("hooks", ""))
    monkeypatch.setattr(runner.W, "rev", lambda *a: "abc")
    monkeypatch.setattr(runner, "_merge_base", lambda *a: ("main", None))


def test_a_full_suite_run_holds_the_ci_full_scope_and_its_class(monkeypatch):
    holds = _hold(monkeypatch)
    _run(monkeypatch, None)  # a whole-suite run plans no scope: it IS the full suite
    runner.run("/repo", Config(), base="main", klass="phase")
    assert holds == [("ci:full", "phase")]


def test_a_selected_run_holds_the_ci_selected_scope(monkeypatch):
    holds = _hold(monkeypatch)
    from ddflow.services.ci_scope import Plan

    _run(monkeypatch, Plan("selected", "selected tests"))
    runner.run("/repo", Config(), base="main", for_item=True)
    assert holds == [("ci:selected", None)]


def test_a_phase_ci_run_names_the_phase_class_and_a_task_does_not():
    from ddflow.api import cirun

    st = NS(items={"P0": NS(kind="phase"), "P0.T1": NS(kind="task")})
    assert cirun._suite_class(st, "P0") == "phase"
    assert cirun._suite_class(st, "P0.T1") is None
    assert cirun._suite_class(st, "") is None


def test_the_phase_suite_run_is_classed_phase(monkeypatch):
    from ddflow.api.lifecycle.complete import checks as C

    calls: list[dict] = []
    monkeypatch.setattr(C.PS, "missing", lambda *a, **k: "a task merged past the last pass")
    monkeypatch.setattr(C.CI, "run", lambda *a, **k: calls.append(k) or NS(ok=True))
    log = NS(read_all=lambda: [], append=lambda *a: None)
    it = NS(id="P0", kind="phase")
    cfg = NS(schedule=NS(phase_full_suite="run"))
    assert C._phase_suite("repo", cfg, log, NS(), it, "agent") == ""
    assert calls and calls[0].get("klass") == "phase" and calls[0].get("full") is True
