"""The pytest worker count is computed at run time (D-agent-test-etiquette)."""

from __future__ import annotations

from types import SimpleNamespace as NS

from ddflow.infra.signals import FakeSource
from ddflow.services import workers as WK


def cfg(workers="auto", lo=1, hi=48, marks=None):
    return NS(
        ci=NS(workers=workers, min_workers=lo, max_workers=hi, suite_min_workers=1),
        schedule=NS(signals=marks or {"load_per_core": {"high": 0.75}}),
    )


def run(c, load, free=0.9, files=None, cores=192):
    return WK.compute(c, files, source=FakeSource({"load": load, "memory_free_frac": free}),
                      cores=cores)  # fmt: skip


def test_quiet_host_uses_the_ceiling():
    assert run(cfg(), 0.0).n == 48


def test_busy_host_is_clamped_up_to_the_floor():
    assert run(cfg(lo=2), 0.9).n == 2


def test_formula_is_cores_times_high_minus_loadavg():
    w = run(cfg(hi=500), 0.5)  # 192*0.75 - 96 = 48
    assert w.n == 48 and w.inputs["loadavg"] == 96.0 and w.inputs["cores"] == 192


def test_never_above_the_selected_files():
    assert run(cfg(), 0.0, files=3).n == 3


def test_memory_pressure_halves_and_critical_floors():
    assert run(cfg(), 0.0, free=0.10).n == 24
    assert run(cfg(lo=2), 0.0, free=0.02).n == 2


def test_fixed_setting_wins():
    w = run(cfg(workers="7"), 0.9)
    assert w.n == 7 and w.inputs["setting"] == "7"


def test_unknown_load_is_bounded():
    assert WK.compute(cfg(), None, source=FakeSource({}), cores=192).n == 16


def test_resolve_substitutes_every_form_and_logs_inputs():
    src = FakeSource({"load": 0.0, "memory_free_frac": 0.9})
    cmd, w = WK.resolve(
        "pytest -n '{workers}' tests/test_a.py tests/test_b.py", cfg(), source=src, cores=192
    )
    assert cmd == "pytest -n 2 tests/test_a.py tests/test_b.py" and w.inputs["files"] == 2


def test_command_without_placeholder_is_untouched():
    assert WK.resolve("pytest -n 4", cfg()) == ("pytest -n 4", None)


def test_ignored_and_deselected_paths_are_not_a_selection():
    c = "pytest -n {workers} --ignore=tests/test_slow.py --deselect tests/test_a.py::t tests/"
    assert WK.count_test_files(c) is None
    assert WK.count_test_files("pytest tests/test_a.py::x tests/test_a.py tests/test_b.py") == 2


def test_unknown_load_respects_the_floor():
    assert WK.compute(cfg(lo=24), None, source=FakeSource({}), cores=192).n == 24


def test_fixed_setting_is_still_capped_by_the_files_and_none_means_auto():
    assert run(cfg(workers="16"), 0.9, files=1).n == 1
    assert run(cfg(workers=None), 0.0).n == 48


def test_the_gate_runner_substitutes_the_workers(tmp_path):
    """Every command that runs goes through run_command_gate: the placeholder never
    reaches the shell, and the inputs are in the evidence."""
    from ddflow.config import Config
    from ddflow.services.gates import GateDef, run_command_gate

    c = Config.load(tmp_path)
    c.ci.workers = "3"
    g = GateDef(id="probe", command="echo n={workers}", cwd="repo")
    outcome, ev = run_command_gate(g, tmp_path, cfg=c)
    assert outcome == "passed" and "n=3" in ev["tail"]
    assert ev["command"] == "echo n={workers}" and ev["command_run"] == "echo n=3"
    assert ev["workers"]["n"] == 3 and ev["workers"]["setting"] == "3"


def holder_cfg(floor, **kw):
    c = cfg(**kw)
    c.ci.suite_min_workers = floor
    return c


def test_suite_lock_holder_is_not_clamped_to_one_worker():
    """B-suite-lock-held-by-n1-run: a busy host gave the lock holder `-n 1` for hours."""
    c = holder_cfg(8)
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.9})  # loadavg >> cores * high
    assert WK.compute(c, None, source=src, cores=192, holding_suite=True).n == 8
    assert WK.compute(c, None, source=src, cores=192).n == 1  # a selected run still yields


def test_suite_floor_never_exceeds_the_ceiling_or_the_files():
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.9})
    assert WK.compute(holder_cfg(8, hi=4), None, source=src, cores=192, holding_suite=True).n == 4
    assert WK.compute(holder_cfg(8), 3, source=src, cores=192, holding_suite=True).n == 3


def test_critical_memory_still_wins_over_the_holder_floor():
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.02})
    assert WK.compute(holder_cfg(8), None, source=src, cores=192, holding_suite=True).n == 1


def test_localize_auto_gives_the_holder_its_floor():
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.9})
    text, w = WK.localize_auto("x: -n auto\ny: -n auto\n", holder_cfg(8), source=src,
                               cores=192, holding_suite=True)  # fmt: skip
    assert text == "x: -n 8\ny: -n 8\n" and w.n == 8


def test_high_memory_halving_does_not_cut_the_holder_below_its_floor():
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.10})  # high, not critical
    assert WK.compute(holder_cfg(8), None, source=src, cores=192, holding_suite=True).n == 8
    assert WK.compute(holder_cfg(8), None, source=src, cores=192).n == 1


def test_an_explicit_worker_count_is_never_raised_by_the_holder_floor():
    src = FakeSource({"load": 1.5, "memory_free_frac": 0.10})
    c = holder_cfg(8, workers="4")
    assert WK.compute(c, None, source=src, cores=192, holding_suite=True).n == 4


def _run_cut(cfg_obj, load=1.5, free=0.9):
    """A loaded host: the load clamp cuts the count below the ceiling."""
    return run(cfg_obj, load, free=free)


def test_a_run_cut_below_the_ceiling_gets_a_longer_timeout_capped_by_the_knob():
    """B2efda94671: fewer workers carry the same suite, slowly, so a timeout sized for an
    idle host dead-ends the gate in `unavailable` before it can record a real outcome."""
    from ddflow.config import Config

    c = Config()
    c.gates.max_run_timeout_s = 21600
    cut = _run_cut(cfg(hi=48))
    assert cut.n < 48
    assert WK.timeout_for(3600, cut, c) == 21600


def test_a_run_at_the_ceiling_keeps_the_declared_timeout():
    from ddflow.config import Config

    c = Config()
    c.gates.max_run_timeout_s = 21600
    full = run(cfg(hi=48), 0.0)  # a quiet host stays at the ceiling: no cut, no scaling
    assert full.n == 48
    assert WK.timeout_for(3600, full, c) == 3600


def test_a_nonpositive_or_unknown_timeout_is_kept_as_declared():
    from ddflow.config import Config

    c = Config()
    cut = _run_cut(cfg(hi=48))
    assert cut.n < 48
    assert WK.timeout_for(0, cut, c) == 0
    assert WK.timeout_for(3600, None, c) == 3600


def test_the_scaling_is_bounded_by_max_run_timeout_s_not_unbounded():
    from ddflow.config import Config

    c = Config()
    c.gates.max_run_timeout_s = 10800
    cut = _run_cut(cfg(hi=48))
    assert cut.n < 48 and WK.timeout_for(3600, cut, c) == 10800


def test_a_ci_run_gets_a_queue_budget_on_top_of_its_run_timeout():
    """B2efda94671: `ddflow ci run --timeout N` queues up to N for the suite lock inside the
    gate's own timer; the queue wait must not eat the run's N seconds."""
    from ddflow.config import Config

    c = Config()
    c.ci.suite_wait_s = 1800
    assert WK.queue_budget_s("ddflow ci run --timeout 3600", c) == 3600
    assert WK.queue_budget_s("uv run ddflow ci run --timeout=900 --full", c) == 900
    assert WK.queue_budget_s("ddflow ci run", c) == 1800  # no override: the knob decides
    # a `--timeout` after the bare `--` belongs to the command it wraps, not to ci
    assert WK.queue_budget_s("ddflow ci run -- pytest --timeout 120", c) == 1800


def test_the_gate_runner_adds_the_queue_budget_to_a_ddflow_ci_command(monkeypatch, tmp_path):
    from ddflow.config import Config
    from ddflow.services import cmdrunner
    from ddflow.services.gates import runner as R
    from ddflow.services.gates.defs import GateDef

    seen: dict = {}

    def fake_run(self, declared, **kw):
        seen[declared.line] = kw["timeout_s"]
        return NS(ran=False, reason="stub", kind="", output="", code=None, elapsed_s=0,
                  waited_s=0)  # fmt: skip

    monkeypatch.setattr(cmdrunner.CommandRunner, "run", fake_run)
    c = Config()
    ci = GateDef(id="ci", command="ddflow ci run --timeout 3600", timeout_s=3600)
    pt = GateDef(id="unit_tests", command="pytest -q tests/test_x.py", timeout_s=3600)
    for g in (ci, pt):
        R._run_holding_the_suite_lock(g, tmp_path, c, {}, None, 0)
    assert seen["ddflow ci run --timeout 3600"] == 7200  # run 3600 + queue 3600
    assert seen["pytest -q tests/test_x.py"] == 3600  # not a ci run: unchanged
