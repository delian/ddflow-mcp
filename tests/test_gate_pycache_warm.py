"""A command gate precompiles its private bytecode cache (TS-gate-pycache).

The gate keeps a fresh, empty PYTHONPYCACHEPREFIX and writes no bytecode, so every process it
started compiled every import again (about 3.9 against 1.6 CPU s per ddflow start). It now
compiles `[gates].pycache_warm` into that private prefix first, with CHECKED_HASH pycs: the
source is hashed on every load, so a precompiled module can never be stale.

GOVERNS: ddflow/services/gates/pycache_warm.py ddflow/adapters/pycompile.py
"""

from __future__ import annotations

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


def test_a_warm_up_that_hangs_is_cut_and_changes_no_outcome(tree):
    (tree / "probe_pkg" / "slow.py").write_text("import time\ntime.sleep(60)\n")
    cfg = _cfg(pycache_warm=["probe_pkg.slow"], pycache_warm_timeout_s=1)
    outcome, ev = _run(tree, "-c pass", cfg)
    assert outcome == "passed", ev
    assert ev["pycache_warm"]["error"], ev["pycache_warm"]


def test_a_failing_gate_still_fails_with_the_cache_warmed(tree):
    outcome, ev = _run(tree, "-c 'raise SystemExit(1)'", _cfg())
    assert outcome == "failed", ev


def test_the_trees_own_virtualenv_is_the_interpreter_for_a_runner(tmp_path):
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    env = {"PATH": "/nonexistent"}
    assert PW.interpreter(["uv", "run", "pytest"], "pytest", tmp_path, env) == str(venv / "python")
    # an interpreter the command names wins
    assert (
        PW.interpreter([sys.executable, "-m", "pytest"], "pytest", tmp_path, env) == sys.executable
    )
    assert PW.interpreter(["pytest"], "pytest", tmp_path / "empty", env) is None
