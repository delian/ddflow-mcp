"""TS-fullrun-conditions: every `ci run` records what it ran under.

Some full runs took twice the CPU of others and the records could not say why: they held no
interpreter, no load during the run and no cost per stage (R-fullrun-cpu-double). The run record
(`ci_run`) now holds them, on a passing run too.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_ci_selected_scope import _branch, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services.ci import conditions as CD
from ddflow.services.cmdrunner import CommandRun

VENV = {".venv/pyvenv.cfg": "home = /opt/py/bin\nuv = 0.11\nversion_info = 3.14.5\n"}


def test_a_full_run_records_interpreter_load_and_cost_per_stage(project, stubs):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n", **VENV})
    res = CI.run(project, Config.load(project), base="main", for_item=True, full=True)
    assert res.ok, res.reason
    got = res.run["conditions"]
    assert got["python"] == "3.14.5"
    assert got["load_per_core_start"] >= 0 and got["load_per_core_end"] >= 0
    stage = got["stages"]["hooks"]
    assert stage["wall_s"] >= 0 and stage["cpu_user_s"] >= 0 and stage["cpu_sys_s"] >= 0


def test_a_full_run_that_passes_keeps_what_its_tests_measured(project, stubs):  # noqa: F811
    """Though pre-commit prints a passing check's output only when asked, and the run's shows none."""
    (stubs.parent / "bin" / "pre-commit").write_text(
        "#!/bin/sh\necho 'tests....Passed'\n"
        """case "$*" in *--verbose*) echo '- hook id: tests'; echo;"""
        """ echo 'ddflow-measure: {"idle_s": 3.5}' ;; esac\n"""
    )
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True, full=True)
    assert res.ok, res.reason
    assert res.run["conditions"]["stages"]["hooks"]["measured"] == [{"idle_s": 3.5}]


def test_a_selected_run_records_each_stage_and_keeps_its_scope_small(project, stubs):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.ok, res.reason
    assert {"hooks", "selected"} <= set(res.run["conditions"]["stages"])
    assert "python" not in res.run["conditions"]  # no venv in this project: not guessed
    assert "conditions" not in res.scope


def test_the_ci_gate_evidence_holds_them(project, stubs):  # noqa: F811
    (project / ".ddflow" / "config.toml").write_text('[gates]\ntask_pipeline = ["ci", "merge"]\n')
    _write(project, {})
    run_cli(project, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    code, out, err = run_cli(
        project, "task", "add", "T1", "--title", "one", "--phase", "P1", "--globs", "pkg/**"
    )
    assert code == 0, out + err
    code, out, err = run_cli(project, "claim", "T1")
    assert code == 0, out + err
    _code, out, _err = run_cli(project, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    _write(tree if tree.is_absolute() else project / tree, {"pkg/mod.py": "A = 2\n", **VENV})
    A.run(project, ref="T1")
    _code, out, _err = run_cli(project, "--json", "show", "T1")
    ci = json.loads(out)["gates"]["ci"]
    assert ci["evidence"]["ci_run"]["conditions"]["python"] == "3.14.5", ci


def test_the_interpreter_is_read_from_either_venv_spelling(tmp_path):
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("home = x\nversion = 3.11.9\n")
    assert CD.python_of(tmp_path) == "3.11.9"
    assert CD.python_of(tmp_path / "absent") == "" == CD.python_of(None)


def test_the_venv_uv_is_told_to_use_is_the_one_read(tmp_path, monkeypatch):
    (tmp_path / ".custom").mkdir()
    (tmp_path / ".custom" / "pyvenv.cfg").write_text("version_info = 3.12.1\n")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", ".custom")
    assert CD.python_of(tmp_path) == "3.12.1"


class _Loads:
    def __init__(self, *values):
        self.values = list(values)

    def sample(self):
        return {"load": self.values.pop(0)}


def test_the_start_load_is_the_one_read_before_the_run_or_nothing(tmp_path, monkeypatch):
    """A later sample never stands in for an unreadable first one."""
    ran = SimpleNamespace(elapsed_s=1.0, resources=None)
    for first, start in ((None, None), (0.5, 0.5)):
        source = _Loads(first, 1.25)
        monkeypatch.setattr(CD.S, "HostSignals", lambda source=source: source)
        scope = SimpleNamespace()
        CD.note(scope, tmp_path)
        CD.note(scope, tmp_path, "hooks", ran)
        assert scope.conditions.get("load_per_core_start") == start
        assert scope.conditions["load_per_core_end"] == 1.25


def test_the_interpreter_is_noted_even_when_no_stage_ran(tmp_path):
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("version_info = 3.11.2\n")
    scope = SimpleNamespace()
    CD.note(scope, tmp_path)
    assert scope.conditions["python"] == "3.11.2"
    assert "load_per_core_end" not in scope.conditions


def test_a_cost_that_was_not_measured_is_left_out(tmp_path):
    used = SimpleNamespace(cpu_user_s=1.5, cpu_sys_s=None)
    scope = SimpleNamespace()
    CD.note(scope, tmp_path, "hooks", SimpleNamespace(elapsed_s=2.0, resources=used))
    assert scope.conditions["stages"]["hooks"] == {"wall_s": 2.0, "cpu_user_s": 1.5}


def _measured(output: str) -> dict:
    scope = SimpleNamespace()
    CD.note(scope, None, "hooks", CommandRun("ran", code=0, elapsed_s=2.0, out=output))
    return scope.conditions["stages"]["hooks"]


def test_what_the_runner_of_a_stage_measured_is_kept():
    """Any runner may print it; pre-commit hides the output of a check that passed."""
    out = 'x....Passed\n- hook id: x\n\nddflow-measure: {"idle_s": 3.5, "workers": 4}\nok\n'
    assert _measured(out) == {"wall_s": 2.0, "measured": [{"idle_s": 3.5, "workers": 4}]}
    assert _measured(out + out)["measured"] == [{"idle_s": 3.5, "workers": 4}] * 2


@pytest.mark.parametrize(
    "said",
    [
        "{",
        "[1]",
        "{}",
        '{"a": "text"}',
        '{"a": true}',
        '{"a": NaN}',
        '{"a": 1e999}',
        '{"a": 1e-9999}',  # would be told as 0
        '{"a": 1}' + " " * 3000,
        '{"a": 1' + "0" * 400 + "}",
        '{"a": {"b": 1}}',
        '{"' + "a" * 3000 + '": 1}',
        "[" * 1500,
    ],
)
def test_a_line_that_is_no_measurement_leaves_the_record_as_it_was(said):
    assert _measured(f"ddflow-measure: {said}\n") == {"wall_s": 2.0}
    assert _measured('say ddflow-measure: {"a": 1}\n') == {"wall_s": 2.0}


def test_a_zero_and_a_line_of_the_longest_length_are_kept():
    assert _measured('ddflow-measure: {"a": 0.0, "b": 0e5}\n')["measured"] == [{"a": 0, "b": 0}]
    line = 'ddflow-measure: {"a": 1}'
    assert _measured(line.ljust(CD.MEASURE_CHARS) + "\n")["measured"] == [{"a": 1}]
    assert _measured(line.ljust(CD.MEASURE_CHARS) + "\r\n")["measured"] == [{"a": 1}]
    assert "measured" not in _measured(line.ljust(CD.MEASURE_CHARS + 1) + "\n")


def test_what_follows_the_mark_is_read_as_json():
    """With the blanks JSON allows and no others, and any name JSON allows."""
    assert _measured('ddflow-measure:  { "a" : 1 }\t\n')["measured"] == [{"a": 1}]
    assert "measured" not in _measured('ddflow-measure: {"a": 1}\u00a0\n')
    assert _measured('ddflow-measure: {"a\u2028b": 1}\n')["measured"] == [{"a\u2028b": 1}]


def test_a_stage_keeps_a_bounded_number_of_them():
    lines = [f'ddflow-measure: {{"n": {n}}}\n' for n in range(100)]
    assert _measured("".join(lines))["measured"] == [{"n": n} for n in range(CD.MAX_MEASURES)]
