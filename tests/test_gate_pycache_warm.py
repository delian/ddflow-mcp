"""A command gate precompiles its private bytecode cache (TS-gate-pycache).

The gate keeps a fresh, empty PYTHONPYCACHEPREFIX and writes no bytecode, so every process it
started compiled every import again (measured: 3.4-4.2 against 1.7 CPU s for one ddflow start, host load 58-96). It now
compiles `[gates].pycache_warm` into that private prefix first, for a gate that names its
interpreter in `gate.<id>.pycache_python`,, with CHECKED_HASH pycs: the
source is hashed on every load, so a precompiled module can never be stale.

GOVERNS: ddflow/services/gates/pycache_warm.py ddflow/adapters/pycompile.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.services.gates import GateDef, run_command_gate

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
    for key, value in gates.items():
        setattr(cfg.gates, key, value)
    return cfg


def _run(
    tree: Path, args: str, cfg: Config, python: str = sys.executable, **gate
) -> tuple[str, dict]:
    g = GateDef(
        id="probe", command=f"{sys.executable} {args}", cwd="repo", pycache_python=python, **gate
    )
    return run_command_gate(g, tree, cfg=cfg)


def test_the_gate_finds_checked_hash_pycs_in_its_private_prefix(tree):
    outcome, ev = _run(tree, "look.py", _cfg())
    assert outcome == "passed", ev
    # 3 = hash based, check the source. `lazy` is compiled too: the whole tree package is.
    assert "used 3" in ev["tail"] and "lazy 3" in ev["tail"], ev["tail"]
    assert ev["pycache_warm"]["compiled"] >= 3, ev["pycache_warm"]
    assert ev["pycache_warm"]["failed"] == 0, ev["pycache_warm"]
    assert not list(tree.rglob("*.pyc")), "the warm-up wrote bytecode into the tree"


def test_an_edit_after_precompiling_is_what_the_gate_runs(tree):
    """Same size, same mtime: a timestamp pyc would run "old"."""
    outcome, ev = _run(tree, "edit.py", _cfg())
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["compiled"] >= 1, "nothing was precompiled: this proves nothing"
    assert "value new" in ev["tail"], f"the gate ran the precompiled old source: {ev['tail']!r}"


def test_the_interpreter_is_the_one_the_gate_names_relative_to_where_it_runs(tree):
    venv = tree / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    outcome, ev = _run(tree, "-c pass", _cfg(), python=".venv/bin/python")
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["compiled"] >= 2, ev["pycache_warm"]


@pytest.mark.parametrize(
    "python,gates,env",
    [
        ("", {}, {}),  # the gate names none: nothing is read from its command
        (sys.executable, {"pycache_warm": []}, {}),
        (sys.executable, {"pycache_warm_timeout_s": 0}, {}),
        (sys.executable, {}, {"PYTHONPYCACHEPREFIX": ""}),  # the private prefix turned off
    ],
    ids=["no-interpreter", "no-modules", "no-time", "prefix-overridden"],
)
def test_no_precompiling_unless_the_gate_asks_for_it(tree, python, gates, env):
    outcome, ev = _run(tree, "-c pass", _cfg(**gates), python=python, env=env)
    assert outcome == "passed", ev
    assert "pycache_warm" not in ev, ev["pycache_warm"]


@pytest.mark.parametrize(
    "option",
    [
        "--check-hash-based-pycs never",
        '--check-hash-based-pycs ne""ver',
        '--check-hash-based-pyc""s never',
        "--check-hash-ba\\sed-pycs never",
    ],
)
def test_a_command_that_mentions_hash_checking_is_left_cold(tree, option):
    """`never` trusts a hash-based pyc unread: a module edited after the warm-up would run old.
    The command is not parsed: naming the option at all is enough."""
    outcome, ev = _run(tree, f"{option} -c pass", _cfg())
    assert outcome == "passed", ev
    assert ev["pycache_warm"] == {"skipped": "the command sets how pycs are checked"}, ev


def test_an_interpreter_that_is_not_there_changes_no_outcome(tree):
    outcome, ev = _run(tree, "-c pass", _cfg(), python=".venv/bin/python")
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["error"] and not ev["pycache_warm"]["compiled"], ev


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


def test_a_failing_gate_still_fails_with_the_cache_warmed(tree):
    outcome, ev = _run(tree, "-c 'raise SystemExit(1)'", _cfg())
    assert outcome == "failed", ev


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


def test_the_gates_interpreter_is_a_config_setting(repo):
    """`gate.<id>.pycache_python` in the project's file reaches the gate definition."""
    from ddflow.services.gates import load_gates

    run_cli(repo, "init")
    run_cli(repo, "config", "--set", "gate.unit_tests.pycache_python", ".venv/bin/python")
    gates = load_gates(repo, Config.load(repo))
    assert gates["unit_tests"].pycache_python == ".venv/bin/python"
    assert gates["ci"].pycache_python == ""


def test_an_optimized_gate_is_warmed_through_its_environment(tree):
    """A `-O` on the command line is not read. `PYTHONOPTIMIZE` in the gate's `env` reaches the
    warm-up and the command alike, so the command finds the opt-1 pycs compiled for it."""
    (tree / "opt.py").write_text(
        "import importlib.util, pathlib, sys\n"
        "src = str(pathlib.Path('probe_pkg/used.py').resolve())\n"
        "pyc = pathlib.Path(importlib.util.cache_from_source(src))\n"
        "print(sys.flags.optimize, '.opt-1.' in pyc.name, pyc.is_file())\n"
    )
    outcome, ev = _run(tree, "opt.py", _cfg(), env={"PYTHONOPTIMIZE": "1"})
    assert outcome == "passed", ev
    assert "1 True True" in ev["tail"], ev["tail"]


def test_the_warm_ups_record_is_kept_when_the_command_turns_out_missing(tree):
    g = GateDef(
        id="probe", command="no-such-program-anywhere", cwd="repo", pycache_python=sys.executable
    )
    outcome, ev = run_command_gate(g, tree, cfg=_cfg())
    assert outcome == "unavailable", ev
    assert ev["pycache_warm"]["compiled"] >= 1, ev
