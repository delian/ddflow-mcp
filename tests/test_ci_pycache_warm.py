"""The tests of `ddflow ci run` fill the ci gate's private bytecode cache themselves.

They run in a scratch tree the gate's warm-up never saw (pycs are keyed by source path), with a
Python known only once they run: a warm-up for another version cost every process of a run a full
compilation (B-ci-pycache-warmed-for-another-python).

GOVERNS: ddflow/services/ci/runner_stages.py ddflow/services/gates/pycache_warm.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config
from ddflow.services.ci import conditions as CD
from ddflow.services.ci import runner, runner_stages
from ddflow.services.gates import GateDef, run_command_gate
from ddflow.services.gates import pycache_warm as PW

LOOK = """
import importlib.util, pathlib
src = str(pathlib.Path("probe_pkg/used.py").resolve())
print("cached", pathlib.Path(importlib.util.cache_from_source(src)).is_file())
"""
USE = f"{sys.executable} -c 'import probe_pkg.used'"
LOOK_AFTER_USE = f"{USE} && {sys.executable} look.py"


@pytest.fixture
def run(tmp_path, monkeypatch):
    """(the scratch tree a run tests in, the ci gate's private prefix), in the gate's environment."""
    scratch, prefix = tmp_path / "scratch", tmp_path / "ddflow-pyc-probe"
    (scratch / "probe_pkg").mkdir(parents=True)
    (scratch / "probe_pkg" / "__init__.py").write_text("")
    (scratch / "probe_pkg" / "used.py").write_text("V = 1\n")
    (scratch / "look.py").write_text(LOOK)
    prefix.mkdir()
    monkeypatch.setenv("DDFLOW_RUNNING_GATE", "ci")
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(prefix))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    return scratch, prefix


def _execute(scratch: Path, cmd: str, scope=None):
    return runner_stages._execute(Config(), scratch, cmd, scope, 120)


def test_what_one_process_of_a_ci_run_compiles_the_next_one_finds(run):
    scratch, prefix = run
    scope, record = SimpleNamespace(scope="full"), {}
    CD.bind(scope, record)
    p, _, _ = _execute(scratch, LOOK_AFTER_USE, scope)
    assert p.code == 0 and "cached True" in p.output, p.output
    assert not list(scratch.rglob("*.pyc")), "bytecode was written into the tree"
    held = record["conditions"]["pycache_files"]
    assert held == {sys.implementation.cache_tag: len(list(prefix.rglob("*.pyc")))}


@pytest.mark.parametrize("unset", ["DDFLOW_RUNNING_GATE", "PYTHONPYCACHEPREFIX"])
def test_a_run_no_gate_started_notes_no_cache(run, monkeypatch, unset):
    scratch, _ = run
    monkeypatch.delenv(unset)
    scope = SimpleNamespace(scope="full", conditions=None)
    assert _execute(scratch, USE, scope)[0].code == 0
    assert "pycache_files" not in scope.conditions


@pytest.mark.parametrize(
    ("gate", "name", "fills"),
    [("ci", "ddflow-pyc-a", True), ("unit_tests", "ddflow-pyc-a", False), ("ci", "mine", False)],
    ids=["the ci gate's own cache", "another gate", "a cache of the user's"],
)
def test_only_the_private_cache_of_the_ci_gate_is_filled(tmp_path, gate, name, fills):
    env = {"DDFLOW_RUNNING_GATE": gate, "PYTHONPYCACHEPREFIX": str(tmp_path / name), "OTHER": "x"}
    no_writing = {"PYTHONDONTWRITEBYTECODE": "1"}
    assert PW._filled_by_the_tests(env | no_writing) == (env if fills else env | no_writing)


def test_an_edit_during_the_run_is_what_the_next_process_runs(run):
    """The cache is only this run's, and a changed source is compiled again."""
    scratch, _ = run
    edit = "import pathlib; pathlib.Path('probe_pkg/used.py').write_text('V = 1 + 41\\\\n')"
    show = "import probe_pkg.used as u; print('value', u.V)"
    p, _, _ = _execute(
        scratch, f'{USE} && {sys.executable} -c "{edit}" && {sys.executable} -c "{show}"'
    )
    assert "value 42" in p.output, p.output


def test_a_named_command_with_output_before_its_own_is_judged_by_its_exit():
    """What stood before a run's output was taken for a sign of more stages; a named command has
    none, and the run crashed."""
    for code, status in ((0, "passed"), (3, "failed")):
        p = SimpleNamespace(code=code, output="", elapsed_s=1.0, resources=None, ran=True)
        got = runner._result(p, "a note\n", "true", "a" * 40, "main", None, Config())
        assert got.status == status


def test_the_prefix_a_gate_makes_is_the_one_recognised_as_its_own(tmp_path):
    g = GateDef(
        id="probe",
        command=f"{sys.executable} -c 'import sys; print(sys.pycache_prefix)'",
        cwd="repo",
    )
    outcome, ev = run_command_gate(g, tmp_path, cfg=Config())
    assert outcome == "passed", ev
    assert Path(ev["tail"].split()[-1]).name.startswith(PW.GATE_PREFIX), ev["tail"]
