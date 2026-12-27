"""`ddflow ci run` tests in a scratch tree the ci gate's warm-up never saw (pycs are keyed by
source path), so it warms that tree itself, with the interpreter `gate.ci.pycache_python` names in
the tree the run was started from.

GOVERNS: ddflow/services/ci/runner_stages.py ddflow/services/gates/pycache_warm.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ddflow.adapters.fakes.pycompile import FakePyCompiler
from ddflow.config import Config
from ddflow.services.ci import runner_stages
from ddflow.services.gates import GateDef, run_command_gate
from ddflow.services.gates import pycache_warm as PW

LOOK = """
import importlib.util, pathlib
src = str(pathlib.Path("probe_pkg/used.py").resolve())
print("cached", pathlib.Path(importlib.util.cache_from_source(src)).is_file())
"""


@pytest.fixture
def trees(tmp_path, monkeypatch):
    """(the tree the run was started from, the scratch tree it tests in, the private prefix)."""
    item, scratch, prefix = tmp_path / "item", tmp_path / "scratch", tmp_path / "ddflow-pyc-probe"
    (item / ".venv" / "bin").mkdir(parents=True)
    (item / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (scratch / "probe_pkg").mkdir(parents=True)
    (scratch / "probe_pkg" / "__init__.py").write_text("")
    (scratch / "probe_pkg" / "used.py").write_text("V = 1\n")
    (scratch / "look.py").write_text(LOOK)
    (scratch / ".ddflow").mkdir()
    (scratch / ".ddflow" / "config.toml").write_text(
        '[gate.ci]\npycache_python = ".venv/bin/python"\n'
    )
    prefix.mkdir()
    monkeypatch.chdir(item)
    monkeypatch.setenv("DDFLOW_RUNNING_GATE", "ci")
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(prefix))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    return item, scratch, prefix


def _cfg() -> Config:
    cfg = Config()
    cfg.gates.pycache_warm = ["probe_pkg.used"]
    return cfg


def test_the_stages_of_a_ci_run_find_the_scratch_tree_precompiled(trees):
    _, scratch, _ = trees
    p, before, _ = runner_stages._execute(_cfg(), scratch, f"{sys.executable} look.py", None, 120)
    assert p.code == 0, p.output
    assert "pycache_warm" in before, "the run does not say that it warmed"
    assert "cached True" in p.output, p.output
    assert not list(scratch.rglob("*.pyc")), "the warm-up wrote bytecode into the tree"


def test_the_interpreter_is_the_one_in_the_tree_the_run_started_from(trees):
    item, scratch, prefix = trees
    env = {"DDFLOW_RUNNING_GATE": "ci", "PYTHONPYCACHEPREFIX": str(prefix), "PATH": ""}
    fake = FakePyCompiler()
    ev = PW._warm_for_ci_tree(_cfg(), scratch, env, compiler=fake)
    assert ev["pycache_warm"]["compiled"] == 1, ev
    assert fake.calls == [(str(item / ".venv" / "bin" / "python"), ("probe_pkg.used",))]


@pytest.mark.parametrize("missing", ["DDFLOW_RUNNING_GATE", "PYTHONPYCACHEPREFIX", "setting"])
def test_a_run_no_warming_gate_started_is_not_warmed(trees, missing):
    """By hand, or with a user's own cache prefix, nothing is written into it."""
    _, scratch, prefix = trees
    env = {"DDFLOW_RUNNING_GATE": "ci", "PYTHONPYCACHEPREFIX": str(prefix)}
    env.pop(missing, None)
    if missing == "setting":
        (scratch / ".ddflow" / "config.toml").write_text("")
    fake = FakePyCompiler()
    assert PW._warm_for_ci_tree(_cfg(), scratch, env, compiler=fake) == {}
    assert not fake.calls


def test_the_tree_warm_up_skips_a_command_that_sets_how_pycs_are_checked(trees):
    _, scratch, _ = trees
    p, _, _ = runner_stages._execute(
        _cfg(), scratch, f"{sys.executable} --check-hash-based-pycs never look.py", None, 120
    )
    assert p.code == 0 and "cached False" in p.output, p.output


def test_a_users_own_cache_prefix_is_left_alone(trees, tmp_path):
    """A gate `env` may point the prefix at a folder of the user's: nothing is written there."""
    _, scratch, _ = trees
    env = {"DDFLOW_RUNNING_GATE": "ci", "PYTHONPYCACHEPREFIX": str(tmp_path / "my-pycache")}
    fake = FakePyCompiler()
    assert PW._warm_for_ci_tree(_cfg(), scratch, env, compiler=fake) == {}
    assert not fake.calls


def test_the_prefix_a_gate_makes_is_the_one_recognised_as_its_own(tmp_path):
    g = GateDef(
        id="probe",
        command=f"{sys.executable} -c 'import sys; print(sys.pycache_prefix)'",
        cwd="repo",
    )
    outcome, ev = run_command_gate(g, tmp_path, cfg=Config())
    assert outcome == "passed", ev
    assert Path(ev["tail"].split()[-1]).name.startswith(PW.GATE_PREFIX), ev["tail"]
