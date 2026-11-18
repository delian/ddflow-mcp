"""A claimed worktree of ddflow gets a `ddflow` that runs its own code (DX-worktree-bin-on-path)."""

import os
import subprocess
from pathlib import Path

from ddflow.services import tree_bin as TB


def _tree(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "ddflow").mkdir()
    (tmp_path / "ddflow" / "__init__.py").write_text("MARK = 'tree'\n")
    (tmp_path / ".git").write_text("gitdir: x\n")
    return tmp_path


def test_shim_runs_the_trees_package(tmp_path):
    tree = _tree(tmp_path)
    (tree / "ddflow" / "__main__.py").write_text("import ddflow; print(ddflow.MARK)\n")
    shim = TB.write_shim(tree)
    assert shim == tree.resolve() / TB.SHIM_REL
    r = subprocess.run([str(shim)], capture_output=True, text=True, cwd="/")
    assert r.stdout.strip() == "tree", r.stderr


def test_no_shim_without_ddflow_source(tmp_path):
    assert TB.write_shim(tmp_path) is None
    assert TB.advice(tmp_path) == ""


def test_advice_names_shim_and_path(tmp_path):
    text = TB.advice(_tree(tmp_path))
    assert str(TB.SHIM_REL) in text and "export PATH=" in text


def test_doctor_warns_when_running_code_is_elsewhere(tmp_path):
    notes = TB.stale_notes(_tree(tmp_path))
    assert len(notes) == 1 and "not the tree you are in" in notes[0]


def test_no_warning_in_the_running_tree():
    from ddflow.infra import paths as PA

    assert TB.stale_notes(PA.package_parent()) == []


def test_shim_does_not_export_pythonpath_for_the_tree(tmp_path):
    """Bce40f8487c: the shim put the tree on PYTHONPATH to run its own code, and that export
    reached the gate process and every child. The ci gate's baseline measurement on the base
    then saw the branch named in its inherited environment and declined it as a leak, so ci
    recorded unavailable and unit_tests refused. The shim must still run the tree's own code,
    without exporting PYTHONPATH and without moving the caller's directory."""
    tree = _tree(tmp_path)
    (tree / "ddflow" / "__main__.py").write_text(
        "import os; print(os.environ.get('PYTHONPATH') or ''); print(os.getcwd())\n"
    )
    shim = TB.write_shim(tree)
    env = {**os.environ, "PYTHONPATH": ""}
    r = subprocess.run([str(shim)], capture_output=True, text=True, cwd="/", env=env)
    printed_path, cwd = r.stdout.splitlines()
    assert printed_path.strip(":") == "", r.stdout or r.stderr
    assert cwd == "/", r.stdout or r.stderr  # the caller's cwd is not the tree


def test_shim_wins_over_a_ddflow_in_the_callers_directory(tmp_path):
    tree = _tree(tmp_path / "wt")
    (tree / "ddflow" / "__main__.py").write_text("import ddflow; print(ddflow.MARK)\n")
    other = tmp_path / "primary"
    (other / "ddflow").mkdir(parents=True)
    (other / "ddflow" / "__init__.py").write_text("MARK = 'primary'\n")
    r = subprocess.run([str(TB.write_shim(tree))], capture_output=True, text=True, cwd=other)
    assert r.stdout.strip() == "tree", r.stderr


def test_advice_falls_back_to_pythonpath_when_the_shim_cannot_be_written(tmp_path, monkeypatch):
    tree = _tree(tmp_path)
    monkeypatch.setattr(
        TB.fsio, "atomic_write", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    assert "export PYTHONPATH=" in TB.advice(tree)


def test_with_shim_on_path_puts_the_shim_dir_first(tmp_path):
    tree = _tree(tmp_path)
    shim = TB.write_shim(tree)
    env = TB.with_shim_on_path({"PATH": "/usr/bin:/bin"}, tree)
    assert env["PATH"].split(":")[0] == str(shim.parent)
    assert env["PATH"].endswith(":/usr/bin:/bin")


def test_with_shim_on_path_is_a_noop_without_a_shim(tmp_path):
    env = TB.with_shim_on_path({"PATH": "/usr/bin"}, tmp_path)
    assert env == {"PATH": "/usr/bin"}


def test_with_shim_on_path_keeps_the_inherited_path_when_none_is_given(tmp_path, monkeypatch):
    tree = _tree(tmp_path)
    shim = TB.write_shim(tree)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = TB.with_shim_on_path({"A": "1"}, tree)
    assert env["PATH"].split(":")[0] == str(shim.parent)
    assert env["PATH"].endswith(":/usr/bin:/bin")


def test_a_gate_command_gets_the_trees_shim_first_on_path(tmp_path):
    from ddflow.services import gates as G

    tree = _tree(tmp_path)
    shim = TB.write_shim(tree)
    gdef = G.GateDef(id="t", command='printf "%s" "$PATH"')
    outcome, ev = G.run_command_gate(gdef, tree)
    assert outcome == "passed", ev
    assert ev["tail"].split(":")[0] == str(shim.parent), ev["tail"]
