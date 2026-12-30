"""`ddflow ci run` tests in a scratch tree the ci gate's warm-up never saw (pycs are keyed by
source path). Which Python the tests there use is known only once they run, so they fill the run's
private cache themselves; a tree that has its interpreter already is warmed with that one.

GOVERNS: ddflow/services/ci/runner_stages.py ddflow/services/gates/pycache_warm.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters.fakes.pycompile import FakePyCompiler
from ddflow.adapters.pycompile import DEFAULT, WarmResult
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


USE = f"{sys.executable} -c 'import probe_pkg.used'"


def _tree_python(scratch: Path) -> Path:
    """The scratch tree gets an interpreter of its own before the run."""
    python = scratch / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    return python


def test_what_one_process_of_a_ci_run_compiles_the_next_one_finds(trees):
    """Nobody knows yet which Python the tests will use (B-ci-pycache-warmed-for-another-python):
    whichever it is, it fills the run's private cache for the processes after it."""
    _, scratch, prefix = trees
    p, before, _ = runner_stages._execute(
        _cfg(), scratch, f"{USE} && {sys.executable} look.py", None, 120
    )
    assert p.code == 0 and "cached True" in p.output, p.output
    assert not list(scratch.rglob("*.pyc")), "bytecode was written into the tree"
    assert list(prefix.rglob("used.*.pyc"))
    assert f"'files': {{'{sys.implementation.cache_tag}': " in before, before


def test_the_tests_fill_the_cache_even_if_the_warm_up_was_for_another_python(trees, monkeypatch):
    """The record says that nothing could read what was warmed: that is no success."""
    _, scratch, prefix = trees
    _tree_python(scratch)

    class Other(FakePyCompiler):
        def warm(self, python, **kw):
            (prefix / "used.cpython-27.pyc").touch()
            return WarmResult(compiled=1, tag="cpython-27")

        def held(self, folder):
            return DEFAULT.held(folder)

    monkeypatch.setattr(PW, "DEFAULT", Other())
    scope, record = SimpleNamespace(scope="full"), {}
    CD.bind(scope, record)
    p, before, _ = runner_stages._execute(
        _cfg(), scratch, f"{USE} && {sys.executable} look.py", scope, 120
    )
    assert p.code == 0 and "cached True" in p.output, p.output
    got = record["conditions"]["pycache"]
    assert got["files"][sys.implementation.cache_tag] >= 1 and got["files"]["cpython-27"] == 1
    assert "cpython-27" in got["warmed_in_vain"] and got["warmed_in_vain"] in before


def test_a_tree_with_its_own_interpreter_is_warmed_with_that_one(trees):
    _, scratch, prefix = trees
    python = _tree_python(scratch)
    env = {"DDFLOW_RUNNING_GATE": "ci", "PYTHONPYCACHEPREFIX": str(prefix), "PATH": ""}
    fake = FakePyCompiler()
    ev = PW._warm_for_ci_tree(_cfg(), scratch, env, compiler=fake)
    assert ev["pycache_warm"]["compiled"] == 1, ev
    assert fake.calls == [(str(python), ("probe_pkg.used",))]


def test_the_interpreter_of_another_tree_is_not_taken_for_the_tests_own(trees):
    """The item's worktree has one, of a version of its own; the scratch tree has none yet."""
    item, scratch, prefix = trees
    assert (item / ".venv/bin/python").exists()
    env = {"DDFLOW_RUNNING_GATE": "ci", "PYTHONPYCACHEPREFIX": str(prefix), "PATH": ""}
    fake = FakePyCompiler()
    ev = PW._warm_for_ci_tree(_cfg(), scratch, env, compiler=fake)
    assert not fake.calls and ".venv/bin/python" in ev["pycache_warm"]["skipped"]


@pytest.mark.parametrize(
    ("gate", "name", "fills"),
    [("ci", "ddflow-pyc-a", True), ("unit_tests", "ddflow-pyc-a", False), ("ci", "mine", False)],
    ids=["the ci gate's own cache", "another gate", "a cache of the user's"],
)
def test_only_the_private_cache_of_the_ci_gate_is_filled(tmp_path, gate, name, fills):
    env = {
        "DDFLOW_RUNNING_GATE": gate,
        "PYTHONPYCACHEPREFIX": str(tmp_path / name),
        "PYTHONDONTWRITEBYTECODE": "1",
        "OTHER": "x",
    }
    got = PW.filled_by_the_tests(env)
    assert ("PYTHONDONTWRITEBYTECODE" not in got) is fills
    assert {k: v for k, v in got.items() if k != "PYTHONDONTWRITEBYTECODE"} == {
        k: v for k, v in env.items() if k != "PYTHONDONTWRITEBYTECODE"
    }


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


def test_a_named_command_with_the_note_before_its_output_is_judged_by_its_exit(trees):
    """What stood before a run's output was taken for a sign of more stages; a named command has
    none, and the run crashed."""
    _, scratch, _ = trees
    for code, status in ((0, "passed"), (3, "failed")):
        cmd = f"{sys.executable} -c 'import probe_pkg.used; raise SystemExit({code})'"
        p, before, _ = runner_stages._execute(_cfg(), scratch, cmd, None, 120)
        assert before
        assert runner._result(p, before, cmd, "a" * 40, "main", None, _cfg()).status == status
