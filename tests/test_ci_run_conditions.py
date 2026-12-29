"""TS-fullrun-conditions: every `ci run` records what it ran under.

Some full runs took twice the CPU of others and the records could not say why: they held no
interpreter, no load during the run and no cost per stage (R-fullrun-cpu-double). The run record
(`ci_run`) now holds them, on a passing run too.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import run_cli
from test_ci_selected_scope import _branch, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services.ci import conditions as CD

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
