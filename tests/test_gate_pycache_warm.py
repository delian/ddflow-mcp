"""A command gate precompiles its private bytecode cache (TS-gate-pycache).

The gate keeps a fresh, empty PYTHONPYCACHEPREFIX and writes no bytecode, so every process it
started compiled every import again (measured: 3.4-4.2 against 1.7 CPU s for one ddflow start, host load 58-96). It now
compiles `[gates].pycache_warm` into that private prefix first, with CHECKED_HASH pycs: the
source is hashed on every load, so a precompiled module can never be stale.

GOVERNS: ddflow/services/gates/pycache_warm.py ddflow/adapters/pycompile.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services.gates import GateDef, run_command_gate
from ddflow.services.gates import pycache_warm as PW

# Says what the gate's own process finds in the private cache for `probe_pkg.<name>`.
LOOK = """
import importlib.util, pathlib, sys
for name in ("used", "lazy"):
    pyc = pathlib.Path(importlib.util.cache_from_source(str(pathlib.Path("probe_pkg", name + ".py").resolve())))
    found = pyc.is_file() and str(pyc).startswith(sys.pycache_prefix)
    print(name, int.from_bytes(pyc.read_bytes()[4:8], "little") if found else "absent")
"""

# Edits a module AFTER the gate precompiled it, keeping its size and mtime, then imports it.
EDIT = """
import os, pathlib
mod = pathlib.Path("probe_pkg/used.py")
st = mod.stat()
mod.write_text('VALUE = "new"\\n')
os.utime(mod, ns=(st.st_atime_ns, st.st_mtime_ns))
import probe_pkg.used
print("value", probe_pkg.used.VALUE)
"""


@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    pkg = tmp_path / "probe_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "used.py").write_text('VALUE = "old"\n')
    (pkg / "lazy.py").write_text("LAZY = 1\n")
    (tmp_path / "look.py").write_text(LOOK)
    (tmp_path / "edit.py").write_text(EDIT)
    return tmp_path


def _cfg(**gates) -> Config:
    cfg = Config()
    cfg.gates.pycache_warm = ["probe_pkg.used"]
    cfg.gates.pycache_warm_commands = [Path(sys.executable).name]
    for key, value in gates.items():
        setattr(cfg.gates, key, value)
    return cfg


def _run(tree: Path, script: str, cfg: Config, **gate) -> tuple[str, dict]:
    g = GateDef(id="probe", command=f"{sys.executable} {script}", cwd="repo", **gate)
    return run_command_gate(g, tree, cfg=cfg)


def test_the_gate_finds_checked_hash_pycs_in_its_private_prefix(tree):
    outcome, ev = _run(tree, "look.py", _cfg())
    assert outcome == "passed", ev
    # 3 = hash based, check the source. `lazy` is compiled too: the whole tree package is.
    assert "used 3" in ev["tail"] and "lazy 3" in ev["tail"], ev["tail"]
    assert ev["pycache_warm"]["compiled"] >= 3, ev["pycache_warm"]
    assert ev["pycache_warm"]["failed"] == 0, ev["pycache_warm"]
    assert not list(tree.rglob("*.pyc")), "the warm-up wrote bytecode into the tree"


def test_a_module_named_like_a_test_is_compiled_and_a_test_directory_is_not(tree):
    """`test_runner.py` in a package is product code; `tests/` is left to pytest's rewriter."""
    (tree / "probe_pkg" / "test_runner.py").write_text("R = 1\n")
    (tree / "probe_pkg" / "tests").mkdir()
    (tree / "probe_pkg" / "tests" / "test_it.py").write_text("T = 1\n")
    (tree / "which.py").write_text(
        "import importlib.util, pathlib\n"
        "for p in ('probe_pkg/test_runner.py', 'probe_pkg/tests/test_it.py'):\n"
        "    print(p, pathlib.Path(importlib.util.cache_from_source(str(pathlib.Path(p).resolve()))).is_file())\n"
    )
    outcome, ev = _run(tree, "which.py", _cfg())
    assert outcome == "passed", ev
    assert "test_runner.py True" in ev["tail"] and "test_it.py False" in ev["tail"], ev["tail"]


def test_an_edit_after_precompiling_is_what_the_gate_runs(tree):
    """Same size, same mtime: a timestamp pyc would run "old"."""
    outcome, ev = _run(tree, "edit.py", _cfg())
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["compiled"] >= 1, "nothing was precompiled: this proves nothing"
    assert "value new" in ev["tail"], f"the gate ran the precompiled old source: {ev['tail']!r}"


@pytest.mark.parametrize(
    "gates,env",
    [
        ({"pycache_warm": []}, {}),
        ({"pycache_warm_timeout_s": 0}, {}),
        ({"pycache_warm_commands": ["pytest"]}, {}),  # the command runs none of them
        ({}, {"PYTHONPYCACHEPREFIX": ""}),  # the gate turned the private prefix off
    ],
    ids=["no-modules", "no-time", "no-python-command", "prefix-overridden"],
)
def test_no_precompiling_when_there_is_nothing_to_gain(tree, gates, env):
    outcome, ev = _run(tree, "-c pass", _cfg(**gates), env=env)
    assert outcome == "passed", ev
    assert "pycache_warm" not in ev, ev["pycache_warm"]


def test_a_compile_failure_is_recorded_and_changes_no_outcome(tree):
    (tree / "probe_pkg" / "broken.py").write_text("def (:\n")
    cfg = _cfg(pycache_warm=["probe_pkg.used", "no_such_module_anywhere"])
    outcome, ev = _run(tree, "-c pass", cfg)
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["failed"] == 1, ev["pycache_warm"]
    assert ev["pycache_warm"]["missing"] == ["no_such_module_anywhere"], ev["pycache_warm"]


def test_a_warm_up_that_hangs_is_cut_and_changes_no_outcome(tree, tmp_path_factory):
    """An installed module (outside the tree) IS imported, to learn what it loads."""
    outside = tmp_path_factory.mktemp("installed")
    (outside / "slow_installed.py").write_text("import time\ntime.sleep(60)\n")
    cfg = _cfg(pycache_warm=["slow_installed"], pycache_warm_timeout_s=1)
    outcome, ev = _run(tree, "-c pass", cfg, env={"PYTHONPATH": str(outside)})
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["error"], ev["pycache_warm"]


def test_the_warm_up_runs_no_code_of_the_tree(tree):
    """A module of the tree is read and compiled, never imported: its side effects would
    happen before the command and could change what the gate judges."""
    (tree / "probe_pkg" / "used.py").write_text(
        "import pathlib\npathlib.Path('ran-by-the-warm-up').write_text('x')\n"
    )
    (tree / "probe_single.py").write_text("open('ran-too', 'w').close()\n")
    cfg = _cfg(pycache_warm=["probe_pkg.used", "probe_single"])
    outcome, ev = _run(tree, "-c pass", cfg)
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["compiled"] >= 3 and "missing" not in ev["pycache_warm"], ev
    assert not list(tree.glob("ran-*")), "the warm-up executed code of the tree"


def test_what_a_tree_module_imports_is_precompiled_too(tree, tmp_path_factory):
    outside = tmp_path_factory.mktemp("installed")
    (outside / "only_imported_by_the_tree.py").write_text("Y = 1\n")
    (tree / "probe_pkg" / "used.py").write_text(
        "try:\n    import only_imported_by_the_tree\nexcept ImportError:\n    pass\n"
        "def later():\n    import only_imported_in_a_function\n"
    )
    (outside / "only_imported_in_a_function.py").write_text("open('ran-lazy', 'w').close()\n")
    (tree / "dep.py").write_text(
        "import importlib.util, pathlib\n"
        f"src = {str(outside / 'only_imported_by_the_tree.py')!r}\n"
        "print('dep', pathlib.Path(importlib.util.cache_from_source(src)).is_file())\n"
    )
    outcome, ev = _run(tree, "dep.py", _cfg(), env={"PYTHONPATH": str(outside)})
    assert outcome == "passed", ev
    assert "dep True" in ev["tail"], ev["tail"]
    assert not (tree / "ran-lazy").exists(), "a function-local import was loaded"


@pytest.mark.parametrize(
    "command,runs",
    [
        ("pytest -q", True),
        ("uv run --with x pytest -n 4", True),
        ("python -m pytest", True),
        ("DDFLOW_X=1 ddflow ci run", True),
        ("true && pytest", True),
        ("echo pytest", False),
        ("grep -r pytest docs", False),
        ("make check", False),
        ("echo -m pytest", False),
        ("echo run pytest", False),
        ("uv run echo pytest", False),
        ("uv run --frozen pytest", True),
        ("uv run python -m pytest", True),
        ("python -c 'pass' -m pytest", False),
        ("python script.py -m pytest", False),
        ("python -W error -m pytest", True),
        ("set -e\npytest -q", True),
        ("uv run --python python3.12 pytest", True),
        ("echo ';' pytest", False),
        ("echo \\; pytest", False),
        ("echo '\\' ; pytest", True),
        ('pytest -k "a or b"', True),
        ("uv run --unknown value pytest", False),
        ("# run pytest\nmake check", False),
        ("poetry run pytest", True),
        ("uv run --with pytest echo hi", False),
    ],
)
def test_only_a_command_that_starts_a_runner_is_warmed(tmp_path, command, runs):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    cfg = Config()
    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    ev = PW._warm_for_gate(cfg, command, tmp_path, env, "p", fake)
    assert bool(ev) is runs, ev


@pytest.mark.parametrize(
    "flag,level",
    [
        ("-O", "1"),
        ("-OO", "2"),
        ("-O -O", "2"),
        ("-BO", "1"),
        ("-W error -O", "1"),
        ("--check-hash-based-pycs always -O", "1"),
    ],
)
def test_the_commands_optimization_level_is_the_one_compiled(tmp_path, flag, level):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    PW._warm_for_gate(Config(), f"{sys.executable} {flag} -m pytest", tmp_path, env, "p", fake)
    assert fake.envs[-1]["PYTHONOPTIMIZE"] == level


def test_a_failing_gate_still_fails_with_the_cache_warmed(tree):
    outcome, ev = _run(tree, "-c 'raise SystemExit(1)'", _cfg())
    assert outcome == "failed", ev


def test_the_interpreter_is_chosen_from_the_command_that_starts_the_runner():
    """`true && pytest`: the head is that segment's, not the whole line's."""
    assert PW._runner("true && pytest -q", ["pytest"]) == (["pytest", "-q"], "pytest")
    words, runner = PW._runner("cd x; uv run pytest", ["pytest"])
    assert (words, runner) == (["uv", "run", "pytest"], "pytest")


def test_a_flag_after_the_module_belongs_to_the_runner_not_to_python(tmp_path):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    PW._warm_for_gate(Config(), f"{sys.executable} -m pytest -O", tmp_path, env, "p", fake)
    assert "PYTHONOPTIMIZE" not in fake.envs[-1]


def test_a_flag_of_a_runner_script_is_not_pythons(tmp_path):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    cfg = Config()
    cfg.gates.pycache_warm_commands = ["myrunner"]
    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("")
    for n, command in enumerate(("myrunner -O", "myrunner python -O"), 1):
        PW._warm_for_gate(cfg, command, tmp_path, env, "p", fake)
        assert len(fake.envs) == n, f"{command}: not warmed, so nothing was checked"
        assert "PYTHONOPTIMIZE" not in fake.envs[-1], command


def test_an_unreadable_path_folder_changes_no_outcome(tree, tmp_path_factory, monkeypatch):
    """`Path.is_file` raises PermissionError there (Python 3.11); the gate must still run."""
    locked = tmp_path_factory.mktemp("path") / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        monkeypatch.setenv("PATH", f"{locked}:{os.environ['PATH']}")
        cfg = _cfg(pycache_warm_commands=["true"])
        g = GateDef(id="probe", command="true", cwd="repo")
        outcome, ev = run_command_gate(g, tree, cfg=cfg)
    finally:
        locked.chmod(0o755)
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["compiled"] >= 1, ev["pycache_warm"]


def test_a_warm_up_that_raises_is_recorded_and_the_gate_still_runs(tmp_path):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    class Refused(FakePyCompiler):
        def interpreter(self, words, runner, cwd, env):
            raise PermissionError(13, "Permission denied")

    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    ev = PW._warm_for_gate(Config(), "pytest", tmp_path, env, "p", Refused())
    assert "Permission denied" in ev["pycache_warm"]["error"], ev


@pytest.mark.parametrize("flag", ["--check-hash-based-pycs never", "--check-hash-based-pycs=never"])
def test_a_command_that_does_not_check_hashes_is_never_warmed(tmp_path, flag):
    """`never` trusts a hash-based pyc unread: a module edited after the warm-up would run old."""
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    command = f"{sys.executable} {flag} -m pytest"
    assert PW._warm_for_gate(Config(), command, tmp_path, env, "p", FakePyCompiler()) == {}


def test_the_optimization_of_a_wrapped_python_behind_wrapper_options(tmp_path):
    from ddflow.adapters.fakes.pycompile import FakePyCompiler

    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("")
    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    command = "uv run --no-sync python -O -m pytest"
    PW._warm_for_gate(Config(), command, tmp_path, env, "p", fake)
    assert fake.envs[-1]["PYTHONOPTIMIZE"] == "1"
